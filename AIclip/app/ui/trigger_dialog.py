"""触发器编辑窗口：多条匹配条件 + 多步操作。"""
from __future__ import annotations

import re

from PySide6.QtCore import QFileInfo, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog,
    QDialogButtonBox, QFileIconProvider, QFormLayout, QGroupBox, QHBoxLayout,
    QLabel, QLineEdit, QListWidget, QListWidgetItem, QMenu, QPlainTextEdit,
    QMessageBox, QPushButton, QSpinBox, QTextEdit, QToolButton, QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout, QWidget,
)

from ..macros import (
    ACTION_TYPES, COMPARE_LABELS, COND_LABEL, COND_TYPES,
    action_summary, normalize_trigger, parse_hist_indices, parse_hist_refs,
)
from .. import winutil
from .process_picker import ProcessPickerDialog, _AimButton


def _hint(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setStyleSheet("color:#8A8A8A;font-size:8.5pt;")
    lbl.setWordWrap(True)
    return lbl


class FieldDialog(QDialog):
    """单行输入弹窗：text（文本）/ int（毫秒）/ choice（下拉选一个）。"""

    def __init__(self, title: str, label: str, value="", kind: str = "text",
                 choices: list[str] | None = None, parent=None):
        super().__init__(parent)
        self._kind = kind
        self.setWindowTitle(title)
        self.setWindowFlag(Qt.WindowMinimizeButtonHint, True)

        lay = QVBoxLayout(self)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.ed = None
        self.spin = None
        self.combo = None
        if kind == "int":
            self.spin = QSpinBox()
            self.spin.setRange(0, 60000)
            self.spin.setSingleStep(50)
            self.spin.setSuffix(" 毫秒")
            try:
                self.spin.setValue(int(value))
            except Exception:
                self.spin.setValue(300)
            form.addRow(label, self.spin)
        elif kind == "choice":
            self.combo = QComboBox()
            items = list(choices or [])
            self.combo.addItems(items)
            if value in items:
                self.combo.setCurrentIndex(items.index(value))
            form.addRow(label, self.combo)
        else:
            self.ed = QLineEdit(str(value or ""))
            form.addRow(label, self.ed)
        lay.addLayout(form)
        lay.addStretch(1)

        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("确定")
        bb.button(QDialogButtonBox.Cancel).setText("取消")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.resize(420, 112)

    def value(self):
        if self._kind == "int":
            return int(self.spin.value())
        if self._kind == "choice":
            return str(self.combo.currentText() or "")
        return self.ed.text()


class AffixDialog(QDialog):
    """添加前后缀：文字前缀/后缀，或勾选「用历史条目」按若干条历史拼上/拼下。"""

    def __init__(self, cur: dict | None = None, parent=None, history_fn=None,
                 item_text_fn=None):
        super().__init__(parent)
        cur = cur or {}
        self._history_fn = history_fn
        self._item_text_fn = item_text_fn
        self._last_preview_html = None
        self.setWindowTitle("添加前后缀")
        self.resize(540, 470)
        self.setWindowFlag(Qt.WindowMinimizeButtonHint, True)

        lay = QVBoxLayout(self)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.ed_prefix = QLineEdit(str(cur.get("prefix", "") or ""))
        self.ed_prefix.setPlaceholderText("加在最前面的文字（可留空）")
        self.ed_suffix = QLineEdit(str(cur.get("suffix", "") or ""))
        self.ed_suffix.setPlaceholderText("加在最后面的文字（可留空）")
        form.addRow("前缀：", self.ed_prefix)
        form.addRow("后缀：", self.ed_suffix)
        lay.addLayout(form)

        hp0 = parse_hist_refs(cur.get("hist_prefix", 0))
        hs0 = parse_hist_refs(cur.get("hist_suffix", 0))
        self.cb_hist = QCheckBox("使用历史条目作为前后缀")
        self.cb_hist.setChecked(bool(hp0 or hs0))
        lay.addWidget(self.cb_hist)

        self.hist_box = QWidget()
        hf = QFormLayout(self.hist_box)
        hf.setContentsMargins(0, 0, 0, 0)
        hf.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)

        ref_ph = "第几行：1=列表第1行，2=第2行…；按ID写 #10084；多条用逗号，如 2,3 或 #10084,#10085"
        self.ed_hp = QLineEdit(",".join(hp0))
        self.ed_hp.setPlaceholderText(ref_ph)
        self.ed_hs = QLineEdit(",".join(hs0))
        self.ed_hs.setPlaceholderText(ref_ph)
        hf.addRow("前缀用：", self.ed_hp)
        hf.addRow("后缀用：", self.ed_hs)

        sep_row = QWidget()
        sr = QHBoxLayout(sep_row)
        sr.setContentsMargins(0, 0, 0, 0)
        sr.setSpacing(4)
        self.cb_sep = QCheckBox("使用分隔符")
        sep_saved = cur.get("hist_sep", " ")
        sep_saved = " " if sep_saved is None else str(sep_saved)
        self.cb_sep.setChecked(bool(sep_saved) or "hist_sep" not in cur)
        self.ed_sep = QLineEdit(sep_saved if sep_saved else " ")
        self.ed_sep.setPlaceholderText("默认一个空格；可填 -、_、| 等；留空=直接拼接")
        sr.addWidget(self.cb_sep)
        sr.addWidget(self.ed_sep, 1)
        hf.addRow("分隔符：", sep_row)

        # 预览：按填写的第几条历史把结果拼出来，方便直接看效果
        prev_row = QWidget()
        pr = QHBoxLayout(prev_row)
        pr.setContentsMargins(0, 0, 0, 0)
        pr.setSpacing(4)
        self.lbl_preview = QLabel("预览（橙=前缀 · 红=复制的文本 · 蓝=后缀；数字=列表行号/#ID）")
        self.lbl_preview.setStyleSheet("color:#6A7A8A;font-size:8.5pt;")
        pr.addWidget(self.lbl_preview)
        pr.addStretch(1)
        self.btn_refresh = QPushButton("刷新")
        self.btn_refresh.setFocusPolicy(Qt.NoFocus)
        self.btn_refresh.setToolTip("重新读取条目内容，刷新预览（改过历史条目内容后点一下）")
        self.btn_refresh.clicked.connect(self._update_preview)
        pr.addWidget(self.btn_refresh)
        self.ed_preview = QTextEdit()
        self.ed_preview.setReadOnly(True)
        self.ed_preview.setMaximumHeight(92)
        self.ed_preview.setStyleSheet(
            "QTextEdit{background:#FBFCFD;border:1px solid #D6DEE6;"
            "border-radius:3px;padding:3px;color:#1A1A1A;}")
        self.ed_preview.setPlaceholderText("填好历史序号后，这里显示拼出来的结果")
        hf.addRow(prev_row)
        hf.addRow(self.ed_preview)
        lay.addWidget(self.hist_box)

        self.cb_special = QCheckBox("允许特殊字符（\\n 换行、\\t 制表符）")
        self.cb_special.setChecked(bool(cur.get("special", False)))
        lay.addWidget(self.cb_special)
        self.cb_per_line = QCheckBox("逐行添加（多行文本每一行都加前后缀）")
        self.cb_per_line.setChecked(bool(cur.get("per_line", False)))
        lay.addWidget(self.cb_per_line)
        tip = QLabel("勾选历史条目后：填数字 = 主界面当前列表的第几行（1=第1行，跟分类/搜索联动）；"
                     "填 #ID = 按条目固定 ID 取正文（如 #10084）。"
                     "前缀/后缀都可填多条（逗号隔开），按填写顺序拼在原文前/后；"
                     "分隔符可填任意字符（空格、-、_ 等），取消勾选「使用分隔符」或留空 = 直接拼接。"
                     "不勾历史就按上面的文字前缀/后缀。")
        tip.setStyleSheet("color:#8A8A8A;font-size:8.5pt;")
        tip.setWordWrap(True)
        lay.addWidget(tip)
        lay.addStretch(1)

        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("确定")
        bb.button(QDialogButtonBox.Cancel).setText("取消")
        bb.accepted.connect(self._on_ok)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

        self.cb_hist.toggled.connect(self._sync_mode)
        self.cb_sep.toggled.connect(self._sync_mode)
        def _refresh(*_a):
            self._sync_mode()
            self._update_preview()
        self.cb_hist.toggled.connect(_refresh)
        for ed in (self.ed_hp, self.ed_hs, self.ed_sep, self.ed_prefix, self.ed_suffix):
            ed.textChanged.connect(self._update_preview)
        self.cb_special.toggled.connect(self._update_preview)
        self._sync_mode()
        self._update_preview()


    def _sync_mode(self) -> None:
        use_hist = self.cb_hist.isChecked()
        self.hist_box.setVisible(use_hist)
        self.ed_prefix.setEnabled(not use_hist)
        self.ed_suffix.setEnabled(not use_hist)
        self.ed_sep.setEnabled(use_hist and self.cb_sep.isChecked())

    def _build_preview_html(self) -> str:
        """按当前填写内容（历史行号/#ID + 分隔符）拼出预览 HTML。"""
        if not self.cb_hist.isChecked():
            return ""
        hp = parse_hist_refs(self.ed_hp.text())
        hs = parse_hist_refs(self.ed_hs.text())
        if not hp and not hs:
            return ""
        texts: list[str] = []
        if self._history_fn is not None:
            try:
                texts = [str(x) for x in (self._history_fn() or [])]
            except Exception:
                texts = []
        if not texts:
            return '<span style="color:#888888;">（没有历史记录可预览）</span>'
        sep = self.ed_sep.text() if self.cb_sep.isChecked() else ""
        if self.cb_special.isChecked():
            sep = sep.replace("\\n", "\n").replace("\\t", "\t")

        def _esc_html(t: str) -> str:
            t = (t.replace("&", "&amp;").replace("<", "&lt;")
                 .replace(">", "&gt;"))
            return t.replace("\n", "<br>")

        def pick(tok: str) -> str:
            tok = str(tok)
            if tok.startswith("#"):
                n = int(tok[1:])
                txt = ""
                if self._item_text_fn is not None:
                    try:
                        txt = str(self._item_text_fn(n) or "")
                    except Exception:
                        txt = ""
                return txt if txt else f"（没有ID {n}的文本）"
            idx = int(tok)
            if 1 <= idx <= len(texts):
                return texts[idx - 1]
            return f"（没有第{idx}条）"

        # 红字段只是占位符，代表「复制的内容」本身，不取真实文本
        cur_text = "[复制的内容]"
        pre_parts = [pick(i) for i in hp]
        suf_parts = [pick(i) for i in hs]
        pre_parts = [p for p in pre_parts if p != ""]
        suf_parts = [p for p in suf_parts if p != ""]
        segs: list[tuple[str, str]] = []
        for p in pre_parts:
            segs.append((p, "#E67E22"))
        if cur_text != "":
            segs.append((cur_text, "#D93025"))
        for p in suf_parts:
            segs.append((p, "#2F80ED"))
        if not segs:
            return ""
        sep_html = _esc_html(sep)
        body = []
        for i, (seg, col) in enumerate(segs):
            if i > 0:
                body.append(f'<span style="color:#888888;">{sep_html}</span>')
            body.append(
                f'<span style="color:{col};font-weight:600;">{_esc_html(seg)}</span>')
        return "".join(body)

    def _update_preview(self) -> None:
        """按当前填写内容（历史条数 + 分隔符）实时预览拼出来的结果。"""
        if not hasattr(self, "ed_preview"):
            return
        html = self._build_preview_html()
        if html == getattr(self, "_last_preview_html", None):
            return          # 没变化不重设，免得预览框闪、选中丢
        self._last_preview_html = html
        if html:
            self.ed_preview.setHtml(html)
        else:
            self.ed_preview.setPlainText("")

    def _on_ok(self) -> None:
        if self.cb_hist.isChecked():
            hp = parse_hist_refs(self.ed_hp.text())
            hs = parse_hist_refs(self.ed_hs.text())
            if not hp and not hs:
                QMessageBox.warning(self, "添加前后缀",
                                    "前缀和后缀至少有一边要填条目（例如 2、2,3 或 #10084）。")
                return
        elif not self.ed_prefix.text() and not self.ed_suffix.text():
            QMessageBox.warning(self, "添加前后缀", "前缀和后缀至少要填一个。")
            return
        self.accept()

    def values(self) -> dict:
        use_hist = self.cb_hist.isChecked()
        pre = "" if use_hist else self.ed_prefix.text()
        suf = "" if use_hist else self.ed_suffix.text()
        hp = parse_hist_refs(self.ed_hp.text()) if use_hist else []
        hs = parse_hist_refs(self.ed_hs.text()) if use_hist else []
        sep = ""
        if use_hist and self.cb_sep.isChecked():
            sep = self.ed_sep.text()
        if self.cb_special.isChecked():
            pre = pre.replace("\\n", "\n").replace("\\t", "\t")
            suf = suf.replace("\\n", "\n").replace("\\t", "\t")
            sep = sep.replace("\\n", "\n").replace("\\t", "\t")
        return {"type": "add_affix", "prefix": pre, "suffix": suf,
                "hist_prefix": hp, "hist_suffix": hs, "hist_sep": sep,
                "special": self.cb_special.isChecked(),
                "per_line": self.cb_per_line.isChecked()}


class AppendLinesDialog(QDialog):
    """追加行：多行文本，处理完原文后另起一行接在下面。"""

    def __init__(self, cur: dict | None = None, parent=None):
        super().__init__(parent)
        cur = cur or {}
        self.setWindowTitle("追加行")
        self.resize(440, 280)
        self.setWindowFlag(Qt.WindowMinimizeButtonHint, True)

        lay = QVBoxLayout(self)
        lay.addWidget(_hint("填要追加到原文下面的内容，每行一行；会从原文下一行开始接上。"))
        self.ed_text = QPlainTextEdit()
        self.ed_text.setPlainText(str(cur.get("value", "") or ""))
        self.ed_text.setPlaceholderText("例如：\n游戏中文名：\n汉化组：")
        lay.addWidget(self.ed_text, 1)

        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("确定")
        bb.button(QDialogButtonBox.Cancel).setText("取消")
        bb.accepted.connect(self._on_ok)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def _on_ok(self) -> None:
        if not self.ed_text.toPlainText().strip():
            QMessageBox.warning(self, "追加行", "追加内容不能为空。")
            return
        self.accept()

    def values(self) -> dict:
        # 去掉末尾多余空行，保留中间换行
        text = self.ed_text.toPlainText().rstrip("\r\n")
        return {"type": "append_lines", "value": text}


class ReplaceDialog(QDialog):
    """文本替换：匹配文本 / 替换文本 / 匹配模式 / 忽略大小写 / 允许特殊字符。"""

    def __init__(self, cur: dict | None = None, parent=None):
        super().__init__(parent)
        cur = cur or {}
        self.setWindowTitle("文本替换")
        self.resize(440, 192)
        self.setWindowFlag(Qt.WindowMinimizeButtonHint, True)

        lay = QVBoxLayout(self)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.ed_find = QLineEdit(str(cur.get("find", "") or ""))
        self.ed_repl = QLineEdit(str(cur.get("repl", "") or ""))
        form.addRow("匹配文本：", self.ed_find)
        form.addRow("替换文本：", self.ed_repl)
        self.cb_mode = QComboBox()
        self.cb_mode.addItem("普通文本", "literal")
        self.cb_mode.addItem("正则表达式", "regex")
        self.cb_mode.setCurrentIndex(1 if cur.get("regex") else 0)
        form.addRow("文本匹配模式：", self.cb_mode)
        lay.addLayout(form)

        self.cb_case = QCheckBox("忽略大小写")
        self.cb_case.setChecked(not bool(cur.get("case_sensitive", True)))
        self.cb_special = QCheckBox("允许特殊字符（\\n 换行、\\t 制表符）")
        self.cb_special.setChecked(bool(cur.get("special", False)))
        lay.addWidget(self.cb_case)
        lay.addWidget(self.cb_special)
        lay.addStretch(1)

        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("确定")
        bb.button(QDialogButtonBox.Cancel).setText("取消")
        bb.accepted.connect(self._on_ok)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def _on_ok(self) -> None:
        if not self.ed_find.text():
            QMessageBox.warning(self, "文本替换", "匹配文本不能为空。")
            return
        if self.cb_mode.currentData() == "regex":
            try:
                re.compile(self.ed_find.text())
            except re.error as e:
                QMessageBox.warning(self, "文本替换", f"正则表达式写错了：{e}")
                return
        self.accept()

    def values(self) -> dict:
        find = self.ed_find.text()
        repl = self.ed_repl.text()
        if self.cb_special.isChecked():
            find = find.replace("\\n", "\n").replace("\\t", "\t")
            repl = repl.replace("\\n", "\n").replace("\\t", "\t")
        return {"type": "replace_text", "find": find, "repl": repl,
                "regex": self.cb_mode.currentData() == "regex",
                "case_sensitive": not self.cb_case.isChecked(),
                "special": self.cb_special.isChecked()}


class _TriggerExcludeDialog(QDialog):
    """单条触发器独立排除项：程序名 或 关键字。"""

    def __init__(self, cur: dict | None = None, parent=None):
        super().__init__(parent)
        cur = cur or {}
        self.setWindowTitle("排除项")
        self.resize(380, 140)
        self.setWindowFlag(Qt.WindowMinimizeButtonHint, True)
        lay = QVBoxLayout(self)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.cb_type = QComboBox()
        self.cb_type.addItem("程序", "program")
        self.cb_type.addItem("关键字", "keyword")
        idx = self.cb_type.findData(str(cur.get("type", "program") or "program"))
        self.cb_type.setCurrentIndex(idx if idx >= 0 else 0)
        self.ed_val = QLineEdit(str(cur.get("value", "") or ""))
        self.ed_val.setPlaceholderText("程序名（如 notepad）或文本关键字")
        form.addRow("类型", self.cb_type)
        form.addRow("内容", self.ed_val)
        lay.addLayout(form)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("确定")
        bb.button(QDialogButtonBox.Cancel).setText("取消")
        bb.accepted.connect(self._on_ok)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def _on_ok(self) -> None:
        if not self.ed_val.text().strip():
            QMessageBox.warning(self, "排除项", "内容不能为空。")
            return
        self.accept()

    def values(self) -> dict:
        return {"type": self.cb_type.currentData() or "program",
                "value": self.ed_val.text().strip()}


class TriggerEditDialog(QDialog):
    """触发器编辑窗口。"""

    def __init__(self, tr: dict | None = None, script_names: list[str] | None = None,
                 parent=None, create_macro=None, history_fn=None, item_text_fn=None):
        super().__init__(parent)
        tr_norm = normalize_trigger(tr or {})
        self._actions: list[dict] = [dict(a) for a in tr_norm.get("actions", [])]
        self._script_names = list(script_names or [])
        self._create_macro = create_macro
        self._history_fn = history_fn
        self._item_text_fn = item_text_fn
        self._last_preview_html = None
        self._child_dlgs: list[QDialog] = []
        self._cond_rows: dict[str, dict] = {}

        self.setWindowTitle("编辑触发器" if tr else "新建触发器")
        self.resize(620, 700)
        self.setWindowFlag(Qt.WindowMinimizeButtonHint, True)

        lay = QVBoxLayout(self)

        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.ed_name = QLineEdit(str(tr_norm.get("name", "") or ""))
        self.ed_name.setPlaceholderText("给触发器起个名字（可留空）")
        form.addRow("名称", self.ed_name)
        self.cb_enabled = QCheckBox("启用这个触发器")
        self.cb_enabled.setChecked(bool(tr_norm.get("enabled", True)))
        form.addRow("", self.cb_enabled)
        self.cb_event = QComboBox()
        self.cb_event.addItem("剪贴板内容变化时", "clipboard")
        ev_idx = self.cb_event.findData(tr_norm.get("event", "clipboard"))
        self.cb_event.setCurrentIndex(ev_idx if ev_idx >= 0 else 0)
        form.addRow("事件", self.cb_event)
        lay.addLayout(form)

        g = QGroupBox("匹配条件（按启用的条件组合匹配；都不勾 = 不限制）")
        vg = QVBoxLayout(g)
        conds = tr_norm.get("conditions", []) or []
        for ctype, _label in COND_TYPES:
            existing = next((c for c in conds if c.get("type") == ctype), None)
            self._build_cond_row(vg, ctype, existing)
        vg.addWidget(_hint(
            "启用的条件会组合起来一起判断：比如勾了「剪贴板文本」和「进程文件名」，"
            "就是文本匹配且来自该进程；只勾「剪贴板文本」就只看文本。"
            "比较方式（仅剪贴板文本）：包含 / 不包含 / 等于 / 不等于 / 为空 / 非空 / "
            "正则表达式 / 通配符。"))
        lay.addWidget(g)


        g2 = QGroupBox("操作（按顺序执行）")
        v2 = QVBoxLayout(g2)
        self.lst_actions = QListWidget()
        self.lst_actions.setMinimumHeight(110)
        self.lst_actions.itemDoubleClicked.connect(lambda *_: self._edit_action())
        v2.addWidget(self.lst_actions)

        row = QHBoxLayout()
        self.btn_add = QToolButton()
        self.btn_add.setText("添加动作")
        self.btn_add.setPopupMode(QToolButton.InstantPopup)
        menu = QMenu(self)
        for key, label in ACTION_TYPES:
            act = menu.addAction(label)
            act.triggered.connect(lambda _=False, k=key: self._add_action(k))
        self.btn_add.setMenu(menu)
        row.addWidget(self.btn_add)
        btn_edit = QPushButton("编辑")
        btn_del = QPushButton("删除")
        btn_up = QPushButton("上移")
        btn_down = QPushButton("下移")
        btn_edit.clicked.connect(self._edit_action)
        btn_del.clicked.connect(self._del_action)
        btn_up.clicked.connect(lambda: self._move_action(-1))
        btn_down.clicked.connect(lambda: self._move_action(1))
        for b in (btn_edit, btn_del, btn_up, btn_down):
            row.addWidget(b)
        row.addStretch(1)
        v2.addLayout(row)
        lay.addWidget(g2)

        g_ex = QGroupBox("这个触发器的独立排除（命中就不跑它，别的触发器不受影响）")
        v_ex = QVBoxLayout(g_ex)
        self.lst_excludes = QListWidget()
        self.lst_excludes.setMaximumHeight(80)
        self.lst_excludes.itemDoubleClicked.connect(lambda *_: self._edit_exclude())
        v_ex.addWidget(self.lst_excludes)
        row_ex = QHBoxLayout()
        btn_ex_new = QPushButton("新建")
        btn_ex_del = QPushButton("删除")
        btn_ex_new.clicked.connect(self._new_exclude)
        btn_ex_del.clicked.connect(self._del_exclude)
        row_ex.addWidget(btn_ex_new)
        row_ex.addWidget(btn_ex_del)
        row_ex.addStretch(1)
        v_ex.addLayout(row_ex)
        lay.addWidget(g_ex)
        self._excludes: list[dict] = [
            dict(e) for e in (tr_norm.get("excludes") or [])
            if isinstance(e, dict) and str(e.get("value", "") or "").strip()]
        self._refresh_excludes()

        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("确定")
        bb.button(QDialogButtonBox.Cancel).setText("取消")
        bb.accepted.connect(self._on_ok)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

        self._refresh_actions()

    # ------------------------------------------------------------ 独立排除
    def _refresh_excludes(self) -> None:
        self.lst_excludes.clear()
        for e in self._excludes:
            typ = "程序" if str(e.get("type", "program")) == "program" else "关键字"
            self.lst_excludes.addItem(QListWidgetItem(f"{typ}：{e.get('value', '')}"))

    def _new_exclude(self) -> None:
        dlg = _TriggerExcludeDialog(None, None)
        def ok(d):
            v = d.values()
            self._excludes.append({"type": v["type"], "value": v["value"],
                                   "enabled": True})
            self._refresh_excludes()
        self._open_child(dlg, ok)

    def _edit_exclude(self) -> None:
        row = self.lst_excludes.currentRow()
        if not (0 <= row < len(self._excludes)):
            return
        cur = self._excludes[row]
        dlg = _TriggerExcludeDialog(cur, None)
        def ok(d):
            v = d.values()
            self._excludes[row] = {"type": v["type"], "value": v["value"],
                                   "enabled": bool(cur.get("enabled", True))}
            self._refresh_excludes()
        self._open_child(dlg, ok)

    def _del_exclude(self) -> None:
        row = self.lst_excludes.currentRow()
        if 0 <= row < len(self._excludes):
            self._excludes.pop(row)
            self._refresh_excludes()

    # ------------------------------------------------------------ 条件行
    def _build_cond_row(self, parent_lay, ctype: str, existing: dict | None) -> None:
        row = QHBoxLayout()
        cb = QCheckBox(COND_LABEL.get(ctype, ctype))
        cb.setMinimumWidth(120)
        row.addWidget(cb)
        combo = None
        case_cb = None
        if ctype == "clipboard_text":
            combo = QComboBox()
            for key, label in COMPARE_LABELS:
                combo.addItem(label, key)
            row.addWidget(combo)
        ed = QLineEdit()
        ed.setPlaceholderText("要匹配的文字")
        row.addWidget(ed, 1)
        if ctype == "clipboard_text":
            case_cb = QCheckBox("区分大小写")
            row.addWidget(case_cb)
        elif ctype == "proc_name":
            btn_pick = QPushButton("选择进程...")
            btn_pick.clicked.connect(lambda _=False, t=ctype: self._pick_process(t))
            row.addWidget(btn_pick)
        elif ctype in ("window_title", "window_class"):
            btn_aim = _AimButton("拖到目标窗口上自动填写")
            btn_aim.hwnd_picked.connect(lambda h, t=ctype: self._aim_fill(t, h))
            row.addWidget(btn_aim)
        parent_lay.addLayout(row)

        if existing:
            cb.setChecked(True)
            if combo is not None:
                idx = combo.findData(existing.get("compare") or "contains")
                combo.setCurrentIndex(idx if idx >= 0 else 0)
            ed.setText(str(existing.get("value", "") or ""))
            if case_cb is not None:
                case_cb.setChecked(bool(existing.get("case_sensitive")))

        self._cond_rows[ctype] = {"cb": cb, "combo": combo, "edit": ed, "case": case_cb}
        cb.toggled.connect(lambda _=False, t=ctype: self._sync_cond_row(t))
        if combo is not None:
            combo.currentIndexChanged.connect(lambda _=0, t=ctype: self._sync_cond_row(t))
        self._sync_cond_row(ctype)

    def _sync_cond_row(self, ctype: str) -> None:
        w = self._cond_rows.get(ctype)
        if not w:
            return
        on = w["cb"].isChecked()
        if w["combo"] is not None:
            w["combo"].setEnabled(on)
            cmp = w["combo"].currentData()
            w["edit"].setEnabled(on and cmp not in ("empty", "not_empty"))
        else:
            w["edit"].setEnabled(on)
        if w["case"] is not None:
            w["case"].setEnabled(on)

    def _pick_process(self, ctype: str) -> None:
        dlg = ProcessPickerDialog(None)

        def on_ok(d):
            name = d.selected_name()
            if name:
                w = self._cond_rows[ctype]
                w["cb"].setChecked(True)
                w["edit"].setText(name)

        self._open_child(dlg, on_ok)

    def _aim_fill(self, ctype: str, hwnd: int) -> None:
        w = self._cond_rows[ctype]
        val = winutil.window_title(hwnd) if ctype == "window_title" else winutil.window_class(hwnd)
        if val:
            w["cb"].setChecked(True)
            w["edit"].setText(val)

    # ------------------------------------------------------------ 操作列表
    def _refresh_actions(self) -> None:
        self.lst_actions.clear()
        for a in self._actions:
            self.lst_actions.addItem(QListWidgetItem(action_summary(a)))

    def _make_action(self, key: str, cur: dict | None = None) -> dict | None:
        """不需要额外输入的操作用：直接生成动作。"""
        return {"type": key, "value": ""}

    def _ask_simple_action(self, key: str, cur: dict | None, on_ok) -> bool:
        """需要填参数的操作：开非阻塞小窗，填完回调 on_ok(动作)。

        返回 True 表示已接管（异步），False 表示直接走 _make_action。
        """
        cur = cur or {}
        if key == "add_affix":
            self._ask_affix(cur, on_ok)
            return True
        if key == "append_lines":
            dlg = AppendLinesDialog(cur, None)
            self._open_child(dlg, lambda d: on_ok(d.values()))
            return True
        if key == "replace_text":
            self._ask_replace(cur, on_ok)
            return True
        if key == "run_macro":
            if not self._script_names:
                QMessageBox.information(self, "运行宏", "还没有宏，先到「脚本」页新建一个。")
                return True
            cur_name = str(cur.get("value", "") or "")
            dlg = FieldDialog("运行宏", "选择宏：", cur_name, kind="choice",
                              choices=list(self._script_names), parent=None)
            self._open_child(dlg, lambda d: on_ok({"type": "run_macro", "value": d.value()}))
            return True
        if key in ("notify", "set_text"):
            label = ("通知内容：" if key == "notify"
                     else "输出文本（可用 {text} 代表当前文本）：")
            dlg = FieldDialog("显示通知" if key == "notify" else "设置输出文本",
                              label, str(cur.get("value", "") or ""), parent=None)
            self._open_child(dlg, lambda d: on_ok({"type": key, "value": d.value()}))
            return True
        if key == "sleep_ms":
            dlg = FieldDialog("等候", "毫秒：", int(cur.get("ms", 300) or 300),
                              kind="int", parent=None)
            self._open_child(dlg, lambda d: on_ok({"type": "sleep_ms", "ms": int(d.value())}))
            return True
        if key == "hotkey":
            dlg = FieldDialog("运行热键", "组合键（例如 ctrl+v）：",
                              str(cur.get("value", "") or ""), parent=None)

            def done(d):
                combo = str(d.value() or "").strip()
                if combo:
                    on_ok({"type": "hotkey", "value": combo})

            self._open_child(dlg, done)
            return True
        return False

    def _open_child(self, dlg: QDialog, on_ok) -> None:
        """非阻塞地打开子弹窗：不挂 parent（独立顶层，可与其他窗口互相覆盖）、
        带最小化、登记进编辑窗名单（主窗口隐藏/恢复时一起走），确定后回调 on_ok。"""
        from .macro_page import adopt_window, register_dialog, unregister_dialog
        dlg.setWindowFlag(Qt.WindowMinimizeButtonHint, True)
        dlg.setModal(False)
        self._child_dlgs.append(dlg)
        register_dialog(dlg)
        adopt_window(dlg, self)

        def _finished(res, d=dlg):
            if d in self._child_dlgs:
                self._child_dlgs.remove(d)
            unregister_dialog(d)
            if res == QDialog.Accepted:
                on_ok(d)
            d.deleteLater()

        dlg.finished.connect(_finished)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _ask_replace(self, cur: dict | None = None, on_ok=None) -> None:
        dlg = ReplaceDialog(cur, None)
        self._open_child(dlg, lambda d: on_ok and on_ok(d.values()))

    def _ask_affix(self, cur: dict | None = None, on_ok=None) -> None:
        dlg = AffixDialog(cur, None, history_fn=self._history_fn,
                          item_text_fn=self._item_text_fn)
        self._open_child(dlg, lambda d: on_ok and on_ok(d.values()))

    def _append_action(self, a: dict) -> None:
        self._actions.append(a)
        self._refresh_actions()

    def _add_action(self, key: str) -> None:
        if key == "run_macro_new":
            self._add_new_macro()
            return
        if self._ask_simple_action(key, None, self._append_action):
            return
        a = self._make_action(key)
        if a is not None:
            self._append_action(a)

    def _add_new_macro(self) -> None:
        from ..macros import TEMPLATE
        from .macro_page import (MacroEditDialog, adopt_window, register_dialog,
                                 unregister_dialog)
        dlg = MacroEditDialog("", TEMPLATE, set(self._script_names), None)
        adopt_window(dlg, self)
        register_dialog(dlg)
        self._child_dlgs.append(dlg)
        dlg.setModal(False)

        def done(res, d=dlg):
            if d in self._child_dlgs:
                self._child_dlgs.remove(d)
            unregister_dialog(d)
            if res == QDialog.Accepted:
                name, code = d.values()
                if name not in self._script_names:
                    self._script_names.append(name)
                if self._create_macro is not None:
                    self._create_macro(name, code)
                self._actions.append({"type": "run_macro", "value": name})
                self._refresh_actions()
            d.deleteLater()

        dlg.finished.connect(done)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _edit_action(self) -> None:
        row = self.lst_actions.currentRow()
        if not (0 <= row < len(self._actions)):
            return
        a = self._actions[row]
        key = a.get("type", "")

        def on_ok(val, r=row):
            if 0 <= r < len(self._actions):
                self._actions[r] = val
                self._refresh_actions()
                self.lst_actions.setCurrentRow(r)

        if self._ask_simple_action(key, a, on_ok):
            return
        new = self._make_action(key, a)
        if new is not None:
            self._actions[row] = new
            self._refresh_actions()
            self.lst_actions.setCurrentRow(row)

    def _del_action(self) -> None:
        row = self.lst_actions.currentRow()
        if not (0 <= row < len(self._actions)):
            return
        self._actions.pop(row)
        self._refresh_actions()

    def _move_action(self, step: int) -> None:
        row = self.lst_actions.currentRow()
        dst = row + step
        if not (0 <= row < len(self._actions)) or not (0 <= dst < len(self._actions)):
            return
        self._actions[row], self._actions[dst] = self._actions[dst], self._actions[row]
        self._refresh_actions()
        self.lst_actions.setCurrentRow(dst)

    # ------------------------------------------------------------ 确定 / 取值
    def _on_ok(self) -> None:
        for _ctype, w in self._cond_rows.items():
            if (w["cb"].isChecked() and w["combo"] is not None
                    and w["combo"].currentData() == "regex"):
                pat = w["edit"].text().replace("\r", "").replace("\n", "")
                if pat:
                    try:
                        re.compile(pat)
                    except re.error as e:
                        QMessageBox.warning(self, "触发器", f"正则表达式写错了：{e}")
                        return
        self.accept()

    def values(self) -> dict:
        conds: list[dict] = []
        for ctype, w in self._cond_rows.items():
            if not w["cb"].isChecked():
                continue
            if ctype == "clipboard_text":
                cmp = w["combo"].currentData() or "contains"
                val = "" if cmp in ("empty", "not_empty") else w["edit"].text()
                val = val.replace("\r", "").replace("\n", "")
                c = {"type": ctype, "compare": cmp, "value": val,
                     "case_sensitive": w["case"].isChecked()}
            else:
                c = {"type": ctype, "value": w["edit"].text()}
            conds.append(c)
        return {
            "name": self.ed_name.text().strip(),
            "enabled": self.cb_enabled.isChecked(),
            "event": self.cb_event.currentData() or "clipboard",
            "conditions": conds,
            "excludes": [dict(e) for e in self._excludes],
            "actions": [dict(a) for a in self._actions],
        }
