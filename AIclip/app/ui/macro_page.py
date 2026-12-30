"""设置 → 剪贴板宏：脚本（Python）+ 触发器两个板块。"""
from __future__ import annotations

import copy
import re
from pathlib import Path

from PySide6.QtCore import QEvent, QItemSelectionModel, QModelIndex, QRect, Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog,
    QDialogButtonBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout,
    QLabel, QLineEdit, QMessageBox, QPushButton, QStyle, QStyledItemDelegate,
    QStyleOptionButton, QStyleOptionViewItem, QTableWidget, QTableWidgetItem,
    QTabWidget, QVBoxLayout, QWidget,
)

from ..macros import (
    TEMPLATE, actions_summary, condition_summary, load_macros, save_macros,
)
from .. import winutil
from .code_editor import PythonCodeEdit
from .trigger_dialog import TriggerEditDialog


def _hint(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setStyleSheet("color:#8A8A8A;font-size:8.5pt;")
    lbl.setWordWrap(True)
    return lbl


class _ClearTable(QTableWidget):
    """点空白清除选中（默认点空白处选中不会消掉）；check_col 列的整格点击切换勾选。"""

    check_col = -1

    def mousePressEvent(self, e) -> None:
        if self.indexAt(e.position().toPoint()).row() < 0:
            self.clearSelection()
            self.selectionModel().setCurrentIndex(
                QModelIndex(), QItemSelectionModel.NoUpdate)
        super().mousePressEvent(e)

    def mouseReleaseEvent(self, e) -> None:
        idx = self.indexAt(e.position().toPoint())
        if idx.isValid() and self.check_col >= 0 and idx.column() == self.check_col:
            it = self.item(idx.row(), idx.column())
            if it is not None and (it.flags() & Qt.ItemIsUserCheckable):
                it.setCheckState(Qt.Unchecked if it.checkState() == Qt.Checked else Qt.Checked)
                e.accept()
                return
        super().mouseReleaseEvent(e)


class _CenterCheckDelegate(QStyledItemDelegate):
    """把表格里的勾选框画在单元格正中间。"""

    def paint(self, painter, option, index) -> None:
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ""
        opt.features &= ~QStyleOptionViewItem.ViewItemFeature.HasCheckIndicator
        style = opt.widget.style() if opt.widget else QApplication.style()
        style.drawControl(QStyle.CE_ItemViewItem, opt, painter, opt.widget)
        checked = int(index.data(Qt.CheckStateRole) or 0) == 2
        cb = QStyleOptionButton()
        cb.rect = QRect(0, 0, 18, 18)
        cb.rect.moveCenter(opt.rect.center())
        cb.state = QStyle.State_Enabled | (QStyle.State_On if checked else QStyle.State_Off)
        style.drawPrimitive(QStyle.PE_IndicatorCheckBox, cb, painter, opt.widget)

    def editorEvent(self, event, model, option, index) -> bool:
        # 勾选切换交给 _ClearTable.mouseReleaseEvent（整格点都算），这里不重复处理
        return False


# 打开着的宏/触发器编辑窗（独立顶层窗口，主窗口隐藏时要一起收掉）
_OPEN_DIALOGS: list = []


def adopt_window(dlg, host=None) -> None:
    """新建的独立顶层窗与宿主保持一致：窗口图标 + 「总是置顶」状态。

    主窗口开了置顶时，子窗口要是没置顶就会被主窗口整个压在底下，点了也上不来。
    """
    try:
        if host is None:
            host = QApplication.activeWindow()
        if host is None:
            return
        try:
            icon = host.windowIcon()
            if icon is not None and not icon.isNull():
                dlg.setWindowIcon(icon)
        except Exception:
            pass
        if winutil.is_topmost(int(host.winId())):
            winutil.set_topmost(int(dlg.winId()), True)
    except Exception:
        pass


def register_dialog(dlg) -> None:
    if dlg not in _OPEN_DIALOGS:
        _OPEN_DIALOGS.append(dlg)


def unregister_dialog(dlg) -> None:
    if dlg in _OPEN_DIALOGS:
        _OPEN_DIALOGS.remove(dlg)


def hide_open_dialogs() -> list:
    """主窗口隐藏时把这些独立顶层窗口一起隐藏，别留在桌面上。

    返回被藏起来的窗口列表，主窗口再显示时按这份名单恢复。
    """
    hidden = []
    for d in list(_OPEN_DIALOGS):
        try:
            if d.isVisible():
                d.hide()
                hidden.append(d)
        except Exception:
            pass
    return hidden


class MacroEditDialog(QDialog):
    """单个宏的编辑窗口：名称 + Python 代码。"""

    def __init__(self, name: str = "", code: str = "", taken: set[str] | None = None,
                 parent=None):
        super().__init__(parent)
        self._taken = taken or set()
        self._orig_name = name
        self.setWindowTitle("编辑宏" if name else "新建宏")
        self.resize(680, 540)
        self.setWindowFlag(Qt.WindowMinimizeButtonHint, True)

        lay = QVBoxLayout(self)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.ed_name = QLineEdit(name)
        self.ed_name.setPlaceholderText("给宏起个名字（触发器里按这个名字选）")
        form.addRow("名称", self.ed_name)
        lay.addLayout(form)

        lay.addWidget(_hint(
            "直接写 Python 代码。可用：text（当前剪贴板文本）、set_text(s)（写回剪贴板）、"
            "get_text()、notify(s)。改完点确定即时生效。"))
        self.ed_code = PythonCodeEdit(code if code else TEMPLATE)
        lay.addWidget(self.ed_code, 1)

        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("确定")
        bb.button(QDialogButtonBox.Cancel).setText("取消")
        btn_import = bb.addButton("导入", QDialogButtonBox.ActionRole)
        btn_import.setToolTip("从 .py / .txt 文件导入代码，替换当前编辑框里的内容")
        btn_import.clicked.connect(self._on_import)
        bb.accepted.connect(self._on_ok)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def _on_import(self) -> None:
        """从文件导入宏代码：支持 .py / .txt，自动认 UTF-8 / GBK 编码。"""
        f, _ = QFileDialog.getOpenFileName(
            self, "导入宏代码", "",
            "Python 脚本 (*.py);;文本文件 (*.txt);;所有文件 (*)")
        if not f:
            return
        text = None
        for enc in ("utf-8-sig", "utf-8", "gbk", "gb18030"):
            try:
                with open(f, "r", encoding=enc) as fp:
                    text = fp.read()
                break
            except (UnicodeDecodeError, OSError):
                continue
        if text is None:
            try:
                with open(f, "r", encoding="utf-8", errors="replace") as fp:
                    text = fp.read()
            except OSError as e:
                QMessageBox.warning(self, "导入", f"读不了这个文件：\n{e}")
                return
        self.ed_code.setPlainText(text)
        # 名称还空着的话，顺手用文件名当宏名
        if not self.ed_name.text().strip():
            try:
                from pathlib import Path
                self.ed_name.setText(Path(f).stem)
            except Exception:
                pass

    def _on_ok(self) -> None:
        name = self.ed_name.text().strip()
        if not name:
            QMessageBox.warning(self, "宏", "名称不能为空。")
            return
        if name != self._orig_name and name in self._taken:
            QMessageBox.warning(self, "宏", f"已经有一个叫「{name}」的宏了。")
            return
        self.accept()

    def values(self) -> tuple[str, str]:
        return self.ed_name.text().strip(), self.ed_code.toPlainText()


class _ExcludeDialog(QDialog):
    """新建/编辑一条全局排除：类型（程序 / 关键字）+ 内容。"""

    def __init__(self, typ: str = "program", value: str = "", parent=None):
        super().__init__(parent)
        self.setWindowTitle("排除项")
        self.resize(420, 170)
        self.setWindowFlag(Qt.WindowMinimizeButtonHint, True)

        lay = QVBoxLayout(self)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.cb_type = QComboBox()
        self.cb_type.addItem("程序（按进程名）", "program")
        self.cb_type.addItem("关键字（文本包含）", "keyword")
        idx = self.cb_type.findData(typ)
        self.cb_type.setCurrentIndex(idx if idx >= 0 else 0)
        self.ed_value = QLineEdit(value)
        self.ed_value.setPlaceholderText("程序名（如 dopus.exe）或文本关键字")
        form.addRow("类型：", self.cb_type)
        form.addRow("内容：", self.ed_value)
        lay.addLayout(form)
        lay.addStretch(1)

        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("确定")
        bb.button(QDialogButtonBox.Cancel).setText("取消")
        bb.accepted.connect(self._on_ok)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def _on_ok(self) -> None:
        if not self.ed_value.text().strip():
            QMessageBox.warning(self, "排除项", "内容不能为空。")
            return
        self.accept()

    def values(self) -> tuple[str, str]:
        return str(self.cb_type.currentData() or "program"), self.ed_value.text().strip()


class MacroPage(QWidget):
    """设置里的「剪贴板宏」页：上 tab 脚本、下 tab 触发器。"""

    def __init__(self, engine=None, parent=None):
        super().__init__(parent)
        self.engine = engine
        self.store = engine.data if engine is not None else load_macros()
        self._dlg_refs: list[QDialog] = []   # 非阻塞子窗口的引用，关了再放
        self._filling = False                # 刷新表格时别把勾选当成用户操作

        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.addWidget(_hint(
            "剪贴板宏：用 Python 写一段脚本，复制文本时按条件自动运行。"
            "这里的修改即时保存、即时生效。"))

        tabs = QTabWidget()
        tabs.addTab(self._tab_scripts(), "脚本")
        tabs.addTab(self._tab_triggers(), "触发器")
        tabs.addTab(self._tab_exclude(), "排除")
        lay.addWidget(tabs, 1)
        self.tabs = tabs
        self._refresh()

    def select_tab(self, index: int) -> None:
        """外部直接打开某个子页：0=脚本 1=触发器 2=排除。"""
        n = self.tabs.count()
        if n:
            self.tabs.setCurrentIndex(max(0, min(n - 1, int(index))))

    # ------------------------------------------------------------ 排除板块
    def _tab_exclude(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.addWidget(_hint(
            "全局排除：命中的文本不跑任何触发器。程序按进程名匹配（.exe 可写可不写，"
            "不区分大小写），关键字是文本里包含它就不处理。"))
        self.tbl_exclude = _ClearTable(0, 3)
        self.tbl_exclude.setHorizontalHeaderLabels(["启用", "类型", "内容"])
        self.tbl_exclude.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tbl_exclude.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tbl_exclude.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tbl_exclude.verticalHeader().setVisible(True)    # 左侧行号 1,2,3...
        self.tbl_exclude.horizontalHeader().setStretchLastSection(True)
        self.tbl_exclude.setColumnWidth(0, 44)
        self.tbl_exclude.setColumnWidth(1, 90)
        # 「启用」列：跟触发器一样，勾选框居中，点格子任意处切换
        self.tbl_exclude.setItemDelegateForColumn(0, _CenterCheckDelegate(self.tbl_exclude))
        self.tbl_exclude.check_col = 0
        self.tbl_exclude.itemDoubleClicked.connect(lambda *_: self._edit_exclude())
        self.tbl_exclude.itemChanged.connect(self._on_exclude_checked)
        v.addWidget(self.tbl_exclude, 1)

        row = QHBoxLayout()
        for text, slot in (("新建", self._new_exclude), ("编辑", self._edit_exclude),
                           ("删除", self._del_exclude),
                           ("上移", lambda: self._move_exclude(-1)),
                           ("下移", lambda: self._move_exclude(1))):
            b = QPushButton(text)
            b.clicked.connect(slot)
            row.addWidget(b)
        row.addStretch(1)
        v.addLayout(row)
        return w

    def _exclude_rows(self) -> list[dict]:
        return [dict(e) for e in self.store.get("excludes", [])
                if isinstance(e, dict)]

    def _on_exclude_checked(self, item: QTableWidgetItem) -> None:
        """点了排除项的「启用」勾：直接改数据并保存，立即生效。"""
        if self._filling or item.column() != 0:
            return
        row = item.row()
        lst = self.store.get("excludes", [])
        if not (0 <= row < len(lst)):
            return
        on = item.checkState() == Qt.Checked
        if bool(lst[row].get("enabled", True)) == on:
            return
        lst[row]["enabled"] = on
        self._commit_excludes()
        if 0 <= row < self.tbl_exclude.rowCount():
            self.tbl_exclude.setCurrentCell(row, 0)

    def _new_exclude(self) -> None:
        dlg = _ExcludeDialog("program", "", None)

        def on_ok(d):
            typ, val = d.values()
            self.store.setdefault("excludes", []).append(
                {"type": typ, "value": val, "enabled": True})
            self._commit_excludes()

        self._open_dialog(dlg, on_ok)

    def _edit_exclude(self) -> None:
        row = self.tbl_exclude.currentRow()
        lst = self.store.get("excludes", [])
        if not (0 <= row < len(lst)):
            return
        cur = lst[row]
        dlg = _ExcludeDialog(str(cur.get("type", "program")),
                             str(cur.get("value", "")), None)

        def on_ok(d):
            typ, val = d.values()
            if 0 <= row < len(lst):
                lst[row] = {"type": typ, "value": val,
                            "enabled": bool(cur.get("enabled", True))}
            self._commit_excludes()

        self._open_dialog(dlg, on_ok)

    def _del_exclude(self) -> None:
        row = self.tbl_exclude.currentRow()
        lst = self.store.get("excludes", [])
        if not (0 <= row < len(lst)):
            return
        lst.pop(row)
        self._commit_excludes()

    def _move_exclude(self, step: int) -> None:
        row = self.tbl_exclude.currentRow()
        lst = self.store.get("excludes", [])
        dst = row + step
        if not (0 <= row < len(lst)) or not (0 <= dst < len(lst)):
            return
        lst[row], lst[dst] = lst[dst], lst[row]
        self._commit_excludes()
        self.tbl_exclude.setCurrentCell(dst, 0)

    def _commit_excludes(self) -> None:
        items = [dict(e) for e in self.store.get("excludes", []) if isinstance(e, dict)]
        self.store["excludes"] = items
        self.store.pop("exclude_programs", None)
        self.store.pop("exclude_keywords", None)
        if self.engine is not None:
            self.engine.data["excludes"] = [dict(e) for e in items]
        save_macros(self.store)
        self._refresh()

    # ------------------------------------------------------------ 脚本板块
    def _tab_scripts(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.addWidget(_hint(
            "每个宏是一段 Python 代码。点「运行」用当前剪贴板内容试一次。"))
        self.tbl_scripts = _ClearTable(0, 1)
        self.tbl_scripts.setHorizontalHeaderLabels(["名称"])
        self.tbl_scripts.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tbl_scripts.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tbl_scripts.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tbl_scripts.verticalHeader().setVisible(True)   # 左侧行号 1,2,3...
        self.tbl_scripts.horizontalHeader().setStretchLastSection(True)
        self.tbl_scripts.itemDoubleClicked.connect(lambda *_: self._edit_script())
        v.addWidget(self.tbl_scripts, 1)

        row = QHBoxLayout()
        for text, slot in (("新建", self._new_script), ("编辑", self._edit_script),
                           ("删除", self._del_script), ("复制", self._dup_script),
                           ("运行", self._run_script),
                           ("导入", self._import_script), ("导出", self._export_script),
                           ("上移", lambda: self._move_script(-1)),
                           ("下移", lambda: self._move_script(1))):
            b = QPushButton(text)
            b.clicked.connect(slot)
            row.addWidget(b)
        row.addStretch(1)
        v.addLayout(row)
        return w

    @staticmethod
    def _copy_name(base: str, taken: list[str]) -> str:
        """给副本起个不重名的名字：原名 副本 / 原名 副本2 / 原名 副本3 …

        对已经是副本的条目（「清理 副本」再复制），接着往上编号，不叠成「副本 副本」。
        """
        base = (base or "未命名").strip()
        m = re.match(r"^(.*?) 副本(\d*)$", base)
        root = m.group(1) if m else base
        # 序号：1 = 「副本」，2 = 「副本2」，3 = 「副本3」…
        n = 1
        if m:
            try:
                n = int(m.group(2) or "1") + 1
            except Exception:
                n = 1
        while True:
            cand = f"{root} 副本" if n == 1 else f"{root} 副本{n}"
            if cand not in taken:
                return cand
            n += 1

    def _dup_script(self) -> None:
        row = self.tbl_scripts.currentRow()
        lst = self.store.get("scripts", [])
        if not (0 <= row < len(lst)):
            return
        new = copy.deepcopy(lst[row])
        new["name"] = self._copy_name(str(new.get("name", "")), self._script_names())
        lst.insert(row + 1, new)
        self._commit()
        self.tbl_scripts.setCurrentCell(row + 1, 0)

    def _move_script(self, step: int) -> None:
        row = self.tbl_scripts.currentRow()
        lst = self.store.get("scripts", [])
        dst = row + step
        if not (0 <= row < len(lst)) or not (0 <= dst < len(lst)):
            return
        lst[row], lst[dst] = lst[dst], lst[row]
        self._commit()
        self.tbl_scripts.setCurrentCell(dst, 0)

    def _script_names(self) -> list[str]:
        return [str(s.get("name")) for s in self.store.get("scripts", [])]

    def _create_macro(self, name: str, code: str) -> None:
        # 触发器窗口里「运行宏：新增宏」新建的宏，直接存进来
        if any(s.get("name") == name for s in self.store.get("scripts", [])):
            return
        self.store.setdefault("scripts", []).append({"name": name, "code": code})
        self._commit()

    def _open_dialog(self, dlg: QDialog, on_ok) -> None:
        """非阻塞地打开子窗口：点确定且通过校验后，在关闭时把结果交给 on_ok。"""
        self._dlg_refs.append(dlg)
        register_dialog(dlg)
        dlg.setModal(False)

        def _finished(res, d=dlg):
            if d in self._dlg_refs:
                self._dlg_refs.remove(d)
            unregister_dialog(d)
            if res == QDialog.Accepted:
                on_ok(d)
            d.deleteLater()

        dlg.finished.connect(_finished)
        adopt_window(dlg, self.window())
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _new_script(self) -> None:
        dlg = MacroEditDialog("", TEMPLATE, set(self._script_names()), None)

        def on_ok(d):
            name, code = d.values()
            self.store.setdefault("scripts", []).append({"name": name, "code": code})
            self._commit()

        self._open_dialog(dlg, on_ok)

    def _edit_script(self) -> None:
        row = self.tbl_scripts.currentRow()
        scripts = self.store.get("scripts", [])
        if not (0 <= row < len(scripts)):
            return
        old = scripts[row]
        old_name = str(old.get("name"))
        taken = set(self._script_names()) - {old_name}
        dlg = MacroEditDialog(old_name, str(old.get("code", "")), taken, None)

        def on_ok(d):
            name, code = d.values()
            old["name"] = name
            old["code"] = code
            if name != old_name:
                # 改名：引用它的触发器跟着改，别断链
                for t in self.store.get("triggers", []):
                    if t.get("script") == old_name:
                        t["script"] = name
                    for a in t.get("actions", []):
                        if a.get("type") == "run_macro" and a.get("value") == old_name:
                            a["value"] = name
            self._commit()

        self._open_dialog(dlg, on_ok)

    def _del_script(self) -> None:
        row = self.tbl_scripts.currentRow()
        scripts = self.store.get("scripts", [])
        if not (0 <= row < len(scripts)):
            return
        name = str(scripts[row].get("name"))
        used = [t for t in self.store.get("triggers", [])
                if t.get("script") == name
                or any(a.get("type") == "run_macro" and a.get("value") == name
                       for a in t.get("actions", []))]
        msg = f"删除宏「{name}」？"
        if used:
            msg += f"\n有 {len(used)} 个触发器用了它，相关的「运行宏」操作会被移除。"
        if QMessageBox.question(self, "删除宏", msg) != QMessageBox.Yes:
            return
        scripts.pop(row)
        if used:
            for t in self.store.get("triggers", []):
                acts = t.get("actions", [])
                if isinstance(acts, list):
                    t["actions"] = [
                        a for a in acts
                        if not (a.get("type") == "run_macro" and a.get("value") == name)]
        self._commit()

    def _run_script(self) -> None:
        row = self.tbl_scripts.currentRow()
        scripts = self.store.get("scripts", [])
        if not (0 <= row < len(scripts)):
            QMessageBox.information(self, "运行宏", "先选一个宏。")
            return
        name = str(scripts[row].get("name"))
        ok, err = self.engine.run_script(name, winutil.clipboard_text()) if self.engine is not None else (False, "宏引擎没启动")
        if ok:
            QMessageBox.information(self, "运行宏", f"已运行「{name}」。")
        else:
            QMessageBox.warning(self, "运行宏", f"「{name}」执行失败：\n{err}")

    def _import_script(self) -> None:
        f, _ = QFileDialog.getOpenFileName(
            self, "导入 Python 脚本", "", "Python 脚本 (*.py);;所有文件 (*)")
        if not f:
            return
        try:
            code = Path(f).read_text(encoding="utf-8")
        except Exception:
            try:
                code = Path(f).read_text(encoding="gbk")
            except Exception as e:
                QMessageBox.warning(self, "导入脚本", f"读不了这个文件：\n{e}")
                return
        name = Path(f).stem
        dlg = MacroEditDialog(name, code, set(self._script_names()), None)

        def on_ok(d):
            n, c = d.values()
            self.store.setdefault("scripts", []).append({"name": n, "code": c})
            self._commit()

        self._open_dialog(dlg, on_ok)

    def _export_script(self) -> None:
        row = self.tbl_scripts.currentRow()
        scripts = self.store.get("scripts", [])
        if not (0 <= row < len(scripts)):
            QMessageBox.information(self, "导出脚本", "先选一个宏。")
            return
        name = str(scripts[row].get("name", "macro"))
        safe = re.sub(r'[\\/:*?"<>|]', "_", name) or "macro"
        f, _ = QFileDialog.getSaveFileName(
            self, "导出 Python 脚本", safe + ".py", "Python 脚本 (*.py)")
        if not f:
            return
        try:
            Path(f).write_text(str(scripts[row].get("code", "")), encoding="utf-8")
        except Exception as e:
            QMessageBox.warning(self, "导出脚本", f"写不了这个文件：\n{e}")
            return
        QMessageBox.information(self, "导出脚本", f"已导出到：\n{f}")

    # ------------------------------------------------------------ 触发器板块
    def _tab_triggers(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.addWidget(_hint(
            "复制了文本之后，按条件自动执行操作。双击一行编辑；「启用」的勾直接点。"))

        self.tbl_triggers = _ClearTable(0, 3)
        self.tbl_triggers.setHorizontalHeaderLabels(["启用", "名称", "条件"])
        self.tbl_triggers.verticalHeader().setVisible(True)
        self.tbl_triggers.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tbl_triggers.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tbl_triggers.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tbl_triggers.horizontalHeader().setStretchLastSection(True)
        self.tbl_triggers.setColumnWidth(0, 44)
        self.tbl_triggers.setColumnWidth(1, 130)
        self.tbl_triggers.setColumnWidth(2, 200)
        # 「启用」列：勾选框画在格子正中，点格子任意处即可切换
        self.tbl_triggers.setItemDelegateForColumn(0, _CenterCheckDelegate(self.tbl_triggers))
        self.tbl_triggers.check_col = 0
        self.tbl_triggers.itemDoubleClicked.connect(lambda *_: self._edit_trigger())
        self.tbl_triggers.itemChanged.connect(self._on_trigger_checked)
        v.addWidget(self.tbl_triggers, 1)

        row = QHBoxLayout()
        btn_new = QPushButton("新建")
        btn_edit = QPushButton("编辑")
        btn_del = QPushButton("删除")
        btn_dup = QPushButton("复制")
        btn_up = QPushButton("上移")
        btn_down = QPushButton("下移")
        btn_up.setToolTip("往上挪，越靠上优先级越高（先匹配先执行）")
        btn_down.setToolTip("往下挪，越靠下优先级越低")
        btn_new.clicked.connect(self._new_trigger)
        btn_edit.clicked.connect(self._edit_trigger)
        btn_del.clicked.connect(self._del_trigger)
        btn_dup.clicked.connect(self._dup_trigger)
        btn_up.clicked.connect(lambda: self._move_trigger(-1))
        btn_down.clicked.connect(lambda: self._move_trigger(1))
        for b in (btn_new, btn_edit, btn_del, btn_dup, btn_up, btn_down):
            row.addWidget(b)
        row.addStretch(1)
        v.addLayout(row)
        return w

    def _new_trigger(self) -> None:
        names = self._script_names()
        if not names:
            QMessageBox.information(self, "触发器", "还没有宏，先到「脚本」页新建一个。")
            return
        dlg = TriggerEditDialog(
            None, names, None, create_macro=self._create_macro,
            history_fn=getattr(self.engine, "history_recent", None),
            item_text_fn=getattr(self.engine, "item_text_by_id", None))

        def on_ok(d):
            self.store.setdefault("triggers", []).append(d.values())
            self._commit()

        self._open_dialog(dlg, on_ok)

    def _edit_trigger(self) -> None:
        row = self.tbl_triggers.currentRow()
        triggers = self.store.get("triggers", [])
        if not (0 <= row < len(triggers)):
            return
        names = self._script_names()
        if not names:
            QMessageBox.information(self, "触发器", "还没有宏，先到「脚本」页新建一个。")
            return
        tr_obj = triggers[row]
        dlg = TriggerEditDialog(
            tr_obj, names, None, create_macro=self._create_macro,
            history_fn=getattr(self.engine, "history_recent", None),
            item_text_fn=getattr(self.engine, "item_text_by_id", None))

        def on_ok(d):
            cur = self.store.get("triggers", [])
            if tr_obj in cur:
                cur[cur.index(tr_obj)] = d.values()
            self._commit()

        self._open_dialog(dlg, on_ok)

    def _dup_trigger(self) -> None:
        row = self.tbl_triggers.currentRow()
        lst = self.store.get("triggers", [])
        if not (0 <= row < len(lst)):
            return
        names = [str(t.get("name", "") or "") for t in lst]
        new = copy.deepcopy(lst[row])
        new["name"] = self._copy_name(str(new.get("name", "") or ""), names)
        lst.insert(row + 1, new)
        self._commit()
        self.tbl_triggers.setCurrentCell(row + 1, 1)

    def _move_trigger(self, step: int) -> None:
        """上移/下移触发器：列表顺序就是优先级（越靠上越先匹配执行）。"""
        row = self.tbl_triggers.currentRow()
        lst = self.store.get("triggers", [])
        dst = row + step
        if not (0 <= row < len(lst)) or not (0 <= dst < len(lst)):
            return
        lst[row], lst[dst] = lst[dst], lst[row]
        self._commit()
        self.tbl_triggers.setCurrentCell(dst, 0)

    def _del_trigger(self) -> None:
        row = self.tbl_triggers.currentRow()
        triggers = self.store.get("triggers", [])
        if not (0 <= row < len(triggers)):
            return
        if QMessageBox.question(self, "删除触发器", "删除选中的触发器？") != QMessageBox.Yes:
            return
        triggers.pop(row)
        self._commit()

    # ------------------------------------------------------------ 公共
    def _commit(self) -> None:
        save_macros(self.store)
        if self.engine is not None:
            self.engine.reload()
            self.store = self.engine.data
        self._refresh()

    def _refresh(self) -> None:
        scripts = self.store.get("scripts", [])
        self.tbl_scripts.setRowCount(len(scripts))
        for i, sc in enumerate(scripts):
            self.tbl_scripts.setItem(i, 0, QTableWidgetItem(str(sc.get("name", ""))))

        rows = self._exclude_rows()
        self._filling = True
        try:
            self.tbl_exclude.setRowCount(len(rows))
            for i, e in enumerate(rows):
                chk = QTableWidgetItem()
                chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled
                             | Qt.ItemIsSelectable)
                chk.setCheckState(Qt.Checked if e.get("enabled", True) else Qt.Unchecked)
                chk.setTextAlignment(Qt.AlignCenter)
                self.tbl_exclude.setItem(i, 0, chk)
                typ = str(e.get("type", "program"))
                self.tbl_exclude.setItem(
                    i, 1, QTableWidgetItem("程序" if typ == "program" else "关键字"))
                self.tbl_exclude.setItem(i, 2, QTableWidgetItem(str(e.get("value", ""))))
        finally:
            self._filling = False

        triggers = self.store.get("triggers", [])
        self._filling = True
        try:
            self.tbl_triggers.setRowCount(len(triggers))
            for i, t in enumerate(triggers):
                # 第一列是可勾选的启用开关（点一下直接开/关，不用进编辑窗）
                chk = QTableWidgetItem()
                chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled
                             | Qt.ItemIsSelectable)
                chk.setCheckState(Qt.Checked if t.get("enabled", True) else Qt.Unchecked)
                chk.setTextAlignment(Qt.AlignCenter)
                self.tbl_triggers.setItem(i, 0, chk)
                vals = [
                    str(t.get("name", "") or "（未命名）"),
                    condition_summary(t),
                ]
                for c, v in enumerate(vals, start=1):
                    self.tbl_triggers.setItem(i, c, QTableWidgetItem(v))
        finally:
            self._filling = False

    def _on_trigger_checked(self, item: QTableWidgetItem) -> None:
        """点了「启用」列的勾：直接改数据并保存（触发立即生效）。"""
        if self._filling or item.column() != 0:
            return
        row = item.row()
        triggers = self.store.get("triggers", [])
        if not (0 <= row < len(triggers)):
            return
        on = item.checkState() == Qt.Checked
        if bool(triggers[row].get("enabled", True)) == on:
            return
        triggers[row]["enabled"] = on
        self._commit()
        # 刷新后把选中行留在原来那行
        if 0 <= row < self.tbl_triggers.rowCount():
            self.tbl_triggers.setCurrentCell(row, 0)
