"""设置对话框。

文案原则：写给人看，不写给人猜。
每个参数都用大白话命名，下面跟一行灰色说明讲清楚「它管什么、什么时候要改」。
"""
from __future__ import annotations

import os
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QGroupBox, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton,
    QSpinBox, QTabWidget, QVBoxLayout, QWidget,
)

from ..config import Config
from ..db import Database
from ..sound import SoundPlayer, default_sound, list_system_sounds


def _hint(text: str) -> QLabel:
    lbl = QLabel(text)
    lbl.setStyleSheet("color:#8A8A8A;font-size:8.5pt;padding:0 0 6px 0;")
    lbl.setWordWrap(True)
    return lbl


class SettingsDialog(QDialog):
    def __init__(self, cfg: Config, db: Database, sound: SoundPlayer | None = None,
                 parent=None, macros=None, macro_tab: int | None = None):
        super().__init__(parent)
        self.cfg = cfg
        self.db = db
        self.sound = sound
        self.macros = macros
        self.setWindowTitle("设置")
        self.resize(560, 620)
        # QDialog 默认只有关闭按钮，加上最小化
        self.setWindowFlag(Qt.WindowMinimizeButtonHint, True)

        tabs = QTabWidget()
        tabs.addTab(self._page_capture(), "记录什么")
        tabs.addTab(self._page_paste(), "双击之后")
        tabs.addTab(self._page_ui(), "外观")
        tabs.addTab(self._page_hotkey(), "热键")
        self.macro_page = self._page_macro()
        tabs.addTab(self.macro_page, "剪贴板宏")

        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("保存")
        bb.button(QDialogButtonBox.Cancel).setText("取消")
        bb.accepted.connect(self._save)
        bb.rejected.connect(self.reject)

        lay = QVBoxLayout(self)
        lay.addWidget(tabs)
        lay.addWidget(bb)
        self.tabs = tabs
        if macro_tab is not None:
            # 从帮助菜单直接打开剪贴板宏：跳到指定子页（0=脚本 1=触发器）
            self.tabs.setCurrentWidget(self.macro_page)
            try:
                self.macro_page.select_tab(int(macro_tab))
            except Exception:
                pass

    # ------------------------------------------------------------ 捕获
    def _page_capture(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)

        g1 = QGroupBox("记录哪些内容")
        f1 = QVBoxLayout(g1)
        self.cb_text = QCheckBox("文字")
        self.cb_text.setChecked(bool(self.cfg["capture_text"]))
        self.cb_img = QCheckBox("图片（截图）")
        self.cb_img.setChecked(bool(self.cfg["capture_images"]))
        self.cb_files = QCheckBox("文件（在资源管理器里复制的文件）")
        self.cb_files.setChecked(bool(self.cfg["capture_files"]))
        for c in (self.cb_text, self.cb_img, self.cb_files):
            f1.addWidget(c)
        lay.addWidget(g1)

        g2 = QGroupBox("细节（不懂就保持默认）")
        form = QFormLayout(g2)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)

        self.sp_debounce = QSpinBox()
        self.sp_debounce.setRange(30, 2000)
        self.sp_debounce.setSuffix(" 毫秒")
        self.sp_debounce.setValue(int(self.cfg["debounce_ms"]))
        form.addRow("复制后稍等一下再记录", self.sp_debounce)
        form.addRow(_hint(
            "有些程序复制时会连着往剪贴板写好几次，等这一下再记录，"
            "免得一次复制存成两条重复的。不用改。"))

        self.sp_maxtext = QSpinBox()
        self.sp_maxtext.setRange(1, 100000)
        self.sp_maxtext.setSuffix(" KB")
        self.sp_maxtext.setValue(int(self.cfg["max_text_kb"]))
        form.addRow("超过多大就不记录", self.sp_maxtext)
        form.addRow(_hint(
            "文字超过这个大小直接跳过，比如误复制了整页网页源码。"))

        self.sp_dedupe = QSpinBox()
        self.sp_dedupe.setRange(0, 500)
        self.sp_dedupe.setSuffix(" 条")
        self.sp_dedupe.setSpecialValueText("不查重")
        self.sp_dedupe.setValue(int(self.cfg["dedupe_window"]))
        form.addRow("跟最近多少条查重", self.sp_dedupe)
        form.addRow(_hint(
            "新复制的和最近这么多条比对，内容一样就不再存一份，"
            "只把原来那条顶到最前面。\n"
            "填 0（不查重）：每次复制、每次从列表里取用，都在历史里新增一条，"
            "旧的也留着——Clipdiary 就是这个行为。"))

        self.sp_maxitems = QSpinBox()
        self.sp_maxitems.setRange(0, 1000000)
        self.sp_maxitems.setSuffix(" 条")
        self.sp_maxitems.setSpecialValueText("不限制")
        self.sp_maxitems.setValue(int(self.cfg["max_items_per_tab"]))
        form.addRow("每个标签最多存", self.sp_maxitems)
        form.addRow(_hint(
            "填 0 就是不限制（推荐，想存多少存多少）。"
            "填了数字，超出后会自动删最旧的，带星标的不会被删。"))
        lay.addWidget(g2)

        g3 = QGroupBox("这些程序复制的东西不记录")
        v3 = QVBoxLayout(g3)
        v3.addWidget(_hint(
            "一行一个程序名，不用写 .exe。常用于密码管理器，避免密码被记下来。"))
        self.ed_ignore = QLineEdit()
        self.ed_ignore.setPlaceholderText("例如：KeePass, 1Password")
        self.ed_ignore.setText(", ".join(self.cfg["ignore_apps"] or []))
        v3.addWidget(self.ed_ignore)
        lay.addWidget(g3)

        g4 = QGroupBox("复制时提示")
        v4 = QVBoxLayout(g4)
        self.cb_sound = QCheckBox("播放声音")
        self.cb_sound.setChecked(bool(self.cfg["sound_enabled"]))
        v4.addWidget(self.cb_sound)

        row = QHBoxLayout()
        row.setSpacing(6)
        self.cb_sound_file = QComboBox()
        self.cb_sound_file.setMinimumWidth(240)
        self._fill_sounds()
        row.addWidget(self.cb_sound_file, 1)

        btn_pick = QPushButton("浏览...")
        btn_pick.setToolTip("选电脑里自己的音频文件（wav / mp3 / flac 等）")
        btn_pick.clicked.connect(self._pick_sound)
        row.addWidget(btn_pick)

        btn_try = QPushButton("试听")
        btn_try.setToolTip("按当前选中的文件放一遍，不受上面勾选框影响")
        btn_try.clicked.connect(self._try_sound)
        row.addWidget(btn_try)
        v4.addLayout(row)
        v4.addWidget(_hint(
            "勾上后每记录一条就响一声。下拉框里是 Windows 自带的音效，"
            "想用自己的点「浏览...」选，选完会自动勾上并试听。"))
        lay.addWidget(g4)

        lay.addStretch(1)
        return w

    # ------------------------------------------------------------ 提示音
    def _fill_sounds(self) -> None:
        self.cb_sound_file.clear()
        cur = str(self.cfg["sound_file"] or "").strip()
        items = list_system_sounds()
        if cur and not any(os.path.normcase(p) == os.path.normcase(cur) for p in items):
            items.insert(0, cur)      # 用户自己的文件放最前面，一眼能看到
        for p in items:
            self.cb_sound_file.addItem(Path(p).name, p)
        if not items:
            return
        # 没配过就落在系统通知音上，而不是列表第一个（那是 Alarm01）
        want = cur or default_sound()
        idx = -1
        if want:
            for i in range(self.cb_sound_file.count()):
                if os.path.normcase(str(self.cb_sound_file.itemData(i))) == os.path.normcase(want):
                    idx = i
                    break
            if idx < 0:
                idx = self.cb_sound_file.findText(Path(want).name)
        self.cb_sound_file.setCurrentIndex(idx if idx >= 0 else 0)

    def _pick_sound(self) -> None:
        f, _ = QFileDialog.getOpenFileName(
            self, "选择提示音", str(Path.home()),
            "音频 (*.wav *.mp3 *.flac *.ogg *.m4a *.aac *.wma);;所有文件 (*)",
        )
        if not f:
            return
        idx = -1
        for i in range(self.cb_sound_file.count()):
            if os.path.normcase(str(self.cb_sound_file.itemData(i))) == os.path.normcase(f):
                idx = i
                break
        if idx < 0:
            self.cb_sound_file.insertItem(0, Path(f).name, f)
            idx = 0
        self.cb_sound_file.setCurrentIndex(idx)
        # 选完直接勾上，否则用户点完浏览发现没声音，会以为是坏的
        self.cb_sound.setChecked(True)
        self._try_sound()

    def _try_sound(self) -> None:
        if self.sound is None:
            return
        path = str(self.cb_sound_file.currentData() or "")
        if not path:
            QMessageBox.information(self, "试听", "还没选文件。")
            return
        if not self.sound.play(path=path, force=True):
            QMessageBox.information(
                self, "试听",
                f"这个文件放不出来：\n{Path(path).name}\n\n换个 wav 格式试试。")

    # ------------------------------------------------------------ 取用
    def _page_paste(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)

        g1 = QGroupBox("双击条目 / 按回车 的时候做什么")
        f1 = QFormLayout(g1)
        f1.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)

        self.cb_mode = QComboBox()
        self.cb_mode.addItem("直接贴到光标处", "direct")
        self.cb_mode.addItem("只复制，我自己按 Ctrl+V", "clipboard")
        self.cb_mode.setCurrentIndex(0 if self.cfg["paste_mode"] == "direct" else 1)
        f1.addRow("动作", self.cb_mode)
        f1.addRow(_hint(
            "直接贴：自动粘贴到刚才那个程序的光标位置。\n"
            "只复制：只把内容放进剪贴板，界面不动。"))
        lay.addWidget(g1)

        g2 = QGroupBox("直接贴的细节")
        f2 = QFormLayout(g2)
        f2.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)

        self.cb_hide = QCheckBox("贴完把 AIclip 藏起来")
        self.cb_hide.setChecked(bool(self.cfg["hide_after_paste"]))
        f2.addRow("", self.cb_hide)
        f2.addRow(_hint(
            "不勾（推荐）：窗口留在原地，只是退到目标程序后面，不会消失。\n"
            "勾上：贴完直接收起来，适合不想让它占地方的时候。"))

        self.sp_pdelay = QSpinBox()
        self.sp_pdelay.setRange(0, 1000)
        self.sp_pdelay.setSuffix(" 毫秒")
        self.sp_pdelay.setValue(int(self.cfg["paste_delay_ms"]))
        f2.addRow("切到目标窗口后等多久再贴", self.sp_pdelay)
        f2.addRow(_hint(
            "粘贴没反应、或者内容贴到一半就断了，把这个数字调大（比如 150）。"))

        self.sp_cdelay = QSpinBox()
        self.sp_cdelay.setRange(0, 1000)
        self.sp_cdelay.setSuffix(" 毫秒")
        self.sp_cdelay.setValue(int(self.cfg["compat_delay_ms"]))
        f2.addRow("再额外多等一会儿", self.sp_cdelay)
        f2.addRow(_hint(
            "远程桌面、虚拟机、部分游戏收不到模拟按键时，调这个。"))
        lay.addWidget(g2)

        # ---- 打开图片用什么程序（F2）
        g3 = QGroupBox("打开图片（图片条目按 F2）")
        f3 = QFormLayout(g3)
        f3.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        row = QHBoxLayout()
        self.ed_viewer = QLineEdit(str(self.cfg["image_viewer_path"] or ""))
        self.ed_viewer.setPlaceholderText("留空 = 系统默认看图工具")
        btn_pick_viewer = QPushButton("浏览...")
        btn_pick_viewer.clicked.connect(self._pick_viewer)
        btn_clear_viewer = QPushButton("用系统默认")
        btn_clear_viewer.clicked.connect(lambda: self.ed_viewer.setText(""))
        row.addWidget(self.ed_viewer, 1)
        row.addWidget(btn_pick_viewer)
        row.addWidget(btn_clear_viewer)
        f3.addRow("程序", row)
        f3.addRow(_hint(
            "留空就用系统默认的看图工具。" + chr(10) +
            "想固定用某个软件（例如 Bandiview），点「浏览...」选它的 exe：" + chr(10) +
            "之后按 F2 都用它打开，已经是那个窗口时会把新图送进去，不再开新窗口。"))
        lay.addWidget(g3)

        lay.addStretch(1)
        return w

    def _pick_viewer(self) -> None:
        """选看图软件的 exe（只认 .exe，避免选到快捷方式）。"""
        f, _ = QFileDialog.getOpenFileName(
            self, "选择看图软件", "", "可执行文件 (*.exe);;所有文件 (*.*)")
        if f:
            self.ed_viewer.setText(f)

    # ------------------------------------------------------------ 界面
    def _page_ui(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)

        g1 = QGroupBox("列表")
        f1 = QFormLayout(g1)
        f1.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)

        self.sp_thumb = QSpinBox()
        self.sp_thumb.setRange(32, 320)
        self.sp_thumb.setSingleStep(8)
        self.sp_thumb.setSuffix(" 像素")
        self.sp_thumb.setValue(int(self.cfg["thumb_height"]))
        f1.addRow("截图预览图的高度", self.sp_thumb)
        f1.addRow(_hint(
            "调大图就大：64 一眼能扫很多条，160 看得清内容，240 就是一屏几张大图。"))

        self.sp_font = QSpinBox()
        self.sp_font.setRange(7, 20)
        self.sp_font.setSuffix(" 号字")
        self.sp_font.setValue(int(self.cfg["font_size"]))
        f1.addRow("文字大小", self.sp_font)

        self.sp_peek = QSpinBox()
        self.sp_peek.setRange(0, 60)
        self.sp_peek.setSuffix(" 秒")
        self.sp_peek.setSpecialValueText("不自动收")
        self.sp_peek.setValue(int(self.cfg["preview_auto_hide_sec"]))
        f1.addRow("选中时的预览浮窗显示", self.sp_peek)
        f1.addRow(_hint(
            "点中一条后旁边弹出的那个浮窗，显示这么多秒就自动收起来。\n"
            "填 0 = 一直显示，直到鼠标移开或滚动列表。"))

        self.cb_newest = QCheckBox("最新复制的排在最上面")
        self.cb_newest.setChecked(bool(self.cfg["newest_on_top"]))
        f1.addRow("", self.cb_newest)

        self.cb_autosel = QCheckBox("复制后自动选中最新的条目")
        self.cb_autosel.setChecked(bool(self.cfg["auto_select_newest"]))
        f1.addRow("", self.cb_autosel)
        f1.addRow(_hint(
            "不勾 = 复制完新内容后，列表光标停在原来选中的那条，"
            "不自动跳到最新那条上。"))

        self.cb_hl = QCheckBox("刚取用的条目显示成红色")
        self.cb_hl.setChecked(bool(self.cfg["highlight_pasted"]))
        f1.addRow("", self.cb_hl)

        self.cb_move = QCheckBox("取用后在历史顶部再记一条")
        self.cb_move.setChecked(bool(self.cfg["move_copied_to_top"]))
        f1.addRow("", self.cb_move)
        f1.addRow(_hint(
            "勾上 = 双击/复制一条之后，原来的条目留在原地并标红，"
            "顶部多出一条同样的（和旧版一致）。\n"
            "不勾 = 只标红，不新增记录，顺序完全不动。"))
        lay.addWidget(g1)

        g2 = QGroupBox("窗口")
        f2 = QVBoxLayout(g2)
        self.cb_geo = QCheckBox("记住窗口位置和大小")
        self.cb_geo.setChecked(bool(self.cfg["remember_geometry"]))
        self.cb_top = QCheckBox("窗口总在最前面")
        self.cb_top.setChecked(bool(self.cfg["always_on_top"]))
        self.cb_tray = QCheckBox("点关闭时收进托盘，而不是退出")
        self.cb_tray.setChecked(bool(self.cfg["close_to_tray"]))
        f2.addWidget(self.cb_geo)
        f2.addWidget(_hint(
            "勾上后，下次启动回到上次关闭时的位置。"
            "不勾就每次由系统摆放，一般会落在屏幕中间。"))
        f2.addWidget(self.cb_top)
        f2.addWidget(self.cb_tray)
        lay.addWidget(g2)

        lay.addStretch(1)
        return w

    # ------------------------------------------------------------ 热键
    def _page_hotkey(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)

        lay.addWidget(_hint(
            "写法：ctrl+d、ctrl+alt+comma、f9。想用逗号句号就写 comma / period。"
            "留空表示不用这个热键。"))

        g1 = QGroupBox("Open")
        f1 = QFormLayout(g1)
        f1.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.ed_main = QLineEdit(self.cfg["hotkey_main"])
        f1.addRow("叫出主窗口", self.ed_main)
        self.ed_prev = QLineEdit(self.cfg["hotkey_quick_prev"])
        f1.addRow("打开独立小窗", self.ed_prev)
        self.ed_mon = QLineEdit(self.cfg["hotkey_toggle_monitor"])
        f1.addRow("开关记录", self.ed_mon)
        self.ed_plain = QLineEdit(self.cfg["hotkey_paste_plain"])
        f1.addRow("粘贴剪贴板内容为纯文本", self.ed_plain)
        self.ed_burst = QLineEdit(self.cfg["hotkey_copy_burst"])
        f1.addRow("复制并打开大爆炸", self.ed_burst)
        lay.addWidget(g1)

        g2 = QGroupBox("Paste menu（就地粘贴菜单）")
        f2 = QFormLayout(g2)
        f2.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.ed_menu = QLineEdit(self.cfg["hotkey_paste_menu"])
        f2.addRow("打开", self.ed_menu)

        self.sp_menu_count = QSpinBox()
        self.sp_menu_count.setRange(1, 36)
        self.sp_menu_count.setSuffix(" 条")
        self.sp_menu_count.setValue(int(self.cfg["paste_menu_count"]))
        f2.addRow("剪辑数量", self.sp_menu_count)

        self.cb_tabs_pos = QComboBox()
        self.cb_tabs_pos.addItem("底端", "bottom")
        self.cb_tabs_pos.addItem("顶端", "top")
        self.cb_tabs_pos.setCurrentIndex(
            1 if str(self.cfg["paste_menu_tabs_pos"]) == "top" else 0)
        f2.addRow("片段", self.cb_tabs_pos)

        self.cb_anchor = QComboBox()
        self.cb_anchor.addItem("光标旁边", "cursor")
        self.cb_anchor.addItem("活动窗口边", "window")
        self.cb_anchor.setCurrentIndex(
            1 if str(self.cfg["paste_menu_anchor"]) == "window" else 0)
        f2.addRow("位置", self.cb_anchor)

        f2.addRow(_hint(
            "在任意程序里按「打开」那个键，就在那儿弹出最近几条剪辑 + 各片段库，"
            "选一条直接贴过去，不用先开主窗口。"))
        lay.addWidget(g2)

        note = QLabel("改完热键要重启程序才生效。")
        note.setStyleSheet("color:#C0504D;font-size:9pt;")
        lay.addWidget(note)
        lay.addStretch(1)
        return w

    # ------------------------------------------------------------ 剪贴板宏
    def _page_macro(self) -> QWidget:
        from .macro_page import MacroPage
        return MacroPage(self.macros, self)

    # ------------------------------------------------------------ 保存
    def _save(self) -> None:
        self.cfg.update(
            capture_text=self.cb_text.isChecked(),
            capture_images=self.cb_img.isChecked(),
            capture_files=self.cb_files.isChecked(),
            debounce_ms=self.sp_debounce.value(),
            max_text_kb=self.sp_maxtext.value(),
            dedupe_window=self.sp_dedupe.value(),
            max_items_per_tab=self.sp_maxitems.value(),
            ignore_apps=[x.strip() for x in self.ed_ignore.text().split(",") if x.strip()],
            sound_enabled=self.cb_sound.isChecked(),
            sound_file=str(self.cb_sound_file.currentData() or ""),
            paste_mode=self.cb_mode.currentData(),
            hide_after_paste=self.cb_hide.isChecked(),
            paste_delay_ms=self.sp_pdelay.value(),
            compat_delay_ms=self.sp_cdelay.value(),
            thumb_height=self.sp_thumb.value(),
            font_size=self.sp_font.value(),
            preview_auto_hide_sec=self.sp_peek.value(),
            newest_on_top=self.cb_newest.isChecked(),
            auto_select_newest=self.cb_autosel.isChecked(),
            highlight_pasted=self.cb_hl.isChecked(),
            move_copied_to_top=self.cb_move.isChecked(),
            remember_geometry=self.cb_geo.isChecked(),
            always_on_top=self.cb_top.isChecked(),
            close_to_tray=self.cb_tray.isChecked(),
            hotkey_main=self.ed_main.text().strip(),
            hotkey_quick_prev=self.ed_prev.text().strip(),
            hotkey_toggle_monitor=self.ed_mon.text().strip(),
            hotkey_paste_menu=self.ed_menu.text().strip(),
            hotkey_paste_plain=self.ed_plain.text().strip(),
            hotkey_copy_burst=self.ed_burst.text().strip(),
            paste_menu_count=self.sp_menu_count.value(),
            paste_menu_tabs_pos=self.cb_tabs_pos.currentData(),
            paste_menu_anchor=self.cb_anchor.currentData(),
            image_viewer_path=self.ed_viewer.text().strip(),
        )
        self.accept()
