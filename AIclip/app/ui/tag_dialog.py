"""设置条目多标签的小对话框。"""
from __future__ import annotations

import re

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QPushButton, QVBoxLayout,
)


def normalize_tags(raw: str) -> list[str]:
    """把输入拆成标签列表：支持逗号/顿号/空格分隔，去重、去空、限长 20 字。"""
    out: list[str] = []
    for p in re.split(r"[,，、\s]+", raw or ""):
        p = p.strip()[:20]
        if p and p not in out:
            out.append(p)
    return out


class TagDialog(QDialog):
    """已有标签打勾 + 输入新标签，确定后把勾选的标签应用到条目。"""

    def __init__(self, all_tags: list[str], checked: list[str],
                 count: int = 1, parent=None):
        super().__init__(parent)
        self.setWindowTitle("设置标签")
        self.resize(320, 360)
        self.setStyleSheet("""
            QDialog{background:#FFFFFF;}
            QListWidget{border:1px solid #D6DEE6;border-radius:4px;
                        background:#FFFFFF;font-size:9pt;}
            QListWidget::item{padding:4px 2px;}
            QLineEdit{border:1px solid #C8D0D8;border-radius:4px;padding:4px 6px;
                      font-size:9pt;}
            QPushButton{padding:4px 14px;border:1px solid #C8C8C8;border-radius:4px;
                        background:#FFFFFF;font-size:9pt;}
            QPushButton:hover{background:#EEF4FB;border-color:#5B9BD5;}
        """)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(6)

        tip = QLabel(f"给选中的 {count} 条记录设置标签（可多选）" if count > 1
                     else "给这条记录设置标签（可多选）")
        tip.setStyleSheet("color:#6A7A8A;font-size:9pt;")
        lay.addWidget(tip)

        self.lst = QListWidget()
        checked_set = set(checked or [])
        seen: list[str] = []
        for t in list(all_tags or []) + list(checked or []):
            if t and t not in seen:
                seen.append(t)
        for t in seen:
            it = QListWidgetItem(t)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Checked if t in checked_set else Qt.Unchecked)
            self.lst.addItem(it)
        lay.addWidget(self.lst, 1)

        self.ed = QLineEdit()
        self.ed.setPlaceholderText("新增标签（多个用空格或逗号隔开，回车勾上）")
        self.ed.returnPressed.connect(self._add_new)
        lay.addWidget(self.ed)

        row = QHBoxLayout()
        row.setSpacing(6)
        row.addStretch(1)
        btn_ok = QPushButton("确定")
        btn_cancel = QPushButton("取消")
        btn_ok.setDefault(True)
        btn_ok.clicked.connect(self._on_ok)
        btn_cancel.clicked.connect(self.reject)
        row.addWidget(btn_cancel)
        row.addWidget(btn_ok)
        lay.addLayout(row)

        self._result: list[str] = []

    def _add_new(self) -> None:
        for t in normalize_tags(self.ed.text()):
            found = False
            for i in range(self.lst.count()):
                it = self.lst.item(i)
                if it.text() == t:
                    it.setCheckState(Qt.Checked)
                    found = True
                    break
            if not found:
                it = QListWidgetItem(t)
                it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
                it.setCheckState(Qt.Checked)
                self.lst.addItem(it)
        self.ed.clear()

    def _on_ok(self) -> None:
        tags: list[str] = []
        # 输入框里还没回车的也算上
        for t in normalize_tags(self.ed.text()):
            if t not in tags:
                tags.append(t)
        for i in range(self.lst.count()):
            it = self.lst.item(i)
            if it.checkState() == Qt.Checked:
                t = it.text().strip()[:20]
                if t and t not in tags:
                    tags.append(t)
        self._result = tags
        self.accept()

    def tags(self) -> list[str]:
        return list(self._result)
