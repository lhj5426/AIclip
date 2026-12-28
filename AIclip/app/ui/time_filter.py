"""按日期/时间筛选的小窗。

点搜索框旁边的「时间」按钮弹出：选日期区间、可选再叠加一个时段，
确定后把条件拼成搜索框认的写法（如「11-09=11-11 09:30-18:00」）填进去，
真正的过滤还是走 db 那一套，不另开查询路径。
"""
from __future__ import annotations

from PySide6.QtCore import QDate, QTime
from PySide6.QtWidgets import (
    QCheckBox, QDateEdit, QDialog, QHBoxLayout, QLabel, QPushButton,
    QTimeEdit, QVBoxLayout,
)

from ..timecond import make_cond


class TimeFilterDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("按时间筛选")
        self.setMinimumWidth(360)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 10)
        lay.setSpacing(8)

        # ---- 日期
        self.cb_date = QCheckBox("按日期")
        self.cb_date.setChecked(True)
        lay.addWidget(self.cb_date)

        row = QHBoxLayout()
        row.setSpacing(6)
        today = QDate.currentDate()
        self.d_from = QDateEdit(today)
        self.d_to = QDateEdit(today)
        for w in (self.d_from, self.d_to):
            w.setCalendarPopup(True)
            w.setDisplayFormat("yyyy-MM-dd")
            w.setMinimumWidth(120)
        row.addWidget(QLabel("从"))
        row.addWidget(self.d_from)
        row.addWidget(QLabel("到"))
        row.addWidget(self.d_to)
        row.addStretch(1)
        lay.addLayout(row)

        # ---- 时段（可选）
        self.cb_time = QCheckBox("再限定时段")
        lay.addWidget(self.cb_time)

        row2 = QHBoxLayout()
        row2.setSpacing(6)
        self.t_from = QTimeEdit(QTime(0, 0))
        self.t_to = QTimeEdit(QTime(23, 59))
        for w in (self.t_from, self.t_to):
            w.setDisplayFormat("HH:mm")
            w.setMinimumWidth(90)
        row2.addWidget(QLabel("从"))
        row2.addWidget(self.t_from)
        row2.addWidget(QLabel("到"))
        row2.addWidget(self.t_to)
        row2.addStretch(1)
        lay.addLayout(row2)

        # ---- 常用快捷
        row3 = QHBoxLayout()
        row3.setSpacing(6)
        for text, fn in (
            ("最近 1 小时", self._pick_last_hour),
            ("今天", self._pick_today),
            ("昨天", self._pick_yesterday),
            ("最近 7 天", self._pick_last_week),
        ):
            b = QPushButton(text)
            b.setStyleSheet(
                "QPushButton{padding:3px 8px;border:1px solid #C8C8C8;"
                "border-radius:3px;background:#FFF;}"
                "QPushButton:hover{background:#EEF4FB;border-color:#5B9BD5;}"
            )
            b.clicked.connect(fn)
            row3.addWidget(b)
        row3.addStretch(1)
        lay.addLayout(row3)

        self.hint = QLabel("")
        self.hint.setStyleSheet("color:#888;font-size:9pt;")
        lay.addWidget(self.hint)

        # ---- 确定 / 取消
        row4 = QHBoxLayout()
        row4.addStretch(1)
        ok = QPushButton("筛选")
        ok.setDefault(True)
        ok.setStyleSheet(
            "QPushButton{padding:4px 14px;border:1px solid #4A8AC4;border-radius:3px;"
            "background:#5B9BD5;color:#FFF;}"
            "QPushButton:hover{background:#4A8AC4;}"
        )
        cancel = QPushButton("取消")
        cancel.setStyleSheet(
            "QPushButton{padding:4px 12px;border:1px solid #C8C8C8;"
            "border-radius:3px;background:#FFF;}"
        )
        ok.clicked.connect(self._on_ok)
        cancel.clicked.connect(self.reject)
        row4.addWidget(ok)
        row4.addWidget(cancel)
        lay.addLayout(row4)

        self.cb_date.toggled.connect(self._sync_enabled)
        self.cb_time.toggled.connect(self._sync_enabled)
        self.d_from.dateChanged.connect(self._sync_hint)
        self.d_to.dateChanged.connect(self._sync_hint)
        self.t_from.timeChanged.connect(self._sync_hint)
        self.t_to.timeChanged.connect(self._sync_hint)
        self._sync_enabled()
        self._sync_hint()

        # 打开时给个合理默认：今天整天
        self.cond = ""

    # ---------------------------------------------------------------- 内部
    def _sync_enabled(self) -> None:
        on_date = self.cb_date.isChecked()
        for w in (self.d_from, self.d_to):
            w.setEnabled(on_date)
        on_time = self.cb_time.isChecked()
        for w in (self.t_from, self.t_to):
            w.setEnabled(on_time)
        self._sync_hint()

    def _current(self) -> str:
        return make_cond(
            self.d_from.date().toString("yyyy-MM-dd") if self.cb_date.isChecked() else "",
            self.d_to.date().toString("yyyy-MM-dd") if self.cb_date.isChecked() else "",
            self.t_from.time().toString("HH:mm") if self.cb_time.isChecked() else "",
            self.t_to.time().toString("HH:mm") if self.cb_time.isChecked() else "",
        )

    def _sync_hint(self) -> None:
        cond = self._current()
        self.hint.setText(f"会填进搜索框：{cond}" if cond else "两项都没勾，等于不加条件")

    def _on_ok(self) -> None:
        self.cond = self._current()
        if not self.cond:
            self.reject()
            return
        self.accept()

    # ---------------------------------------------------------------- 快捷
    def _pick_last_hour(self) -> None:
        now = QTime.currentTime()
        self.cb_date.setChecked(True)
        self.cb_time.setChecked(True)
        self.d_from.setDate(QDate.currentDate())
        self.d_to.setDate(QDate.currentDate())
        self.t_from.setTime(now.addSecs(-3600))
        self.t_to.setTime(now)

    def _pick_today(self) -> None:
        self.cb_date.setChecked(True)
        self.cb_time.setChecked(False)
        today = QDate.currentDate()
        self.d_from.setDate(today)
        self.d_to.setDate(today)

    def _pick_yesterday(self) -> None:
        self.cb_date.setChecked(True)
        self.cb_time.setChecked(False)
        y = QDate.currentDate().addDays(-1)
        self.d_from.setDate(y)
        self.d_to.setDate(y)

    def _pick_last_week(self) -> None:
        self.cb_date.setChecked(True)
        self.cb_time.setChecked(False)
        today = QDate.currentDate()
        self.d_from.setDate(today.addDays(-6))
        self.d_to.setDate(today)
