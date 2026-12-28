"""全局配置：JSON 落盘，带默认值与热更新。"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

APP_NAME = "AIclip"

# ---------------------------------------------------------------- 路径
if getattr(sys, "frozen", False):
    ROOT = Path(sys.executable).parent
else:
    ROOT = Path(__file__).resolve().parent.parent

DATA_DIR = ROOT / "data"
IMAGES_DIR = DATA_DIR / "images"
THUMBS_DIR = DATA_DIR / "thumbs"
DB_PATH = DATA_DIR / "clipdesk.db"
CONFIG_PATH = ROOT / "config.json"
LOG_PATH = DATA_DIR / "clipdesk.log"

for _d in (DATA_DIR, IMAGES_DIR, THUMBS_DIR):
    _d.mkdir(parents=True, exist_ok=True)


DEFAULTS: dict[str, Any] = {
    # ---- 捕获 ----
    "capture_text": True,
    "capture_images": True,
    "capture_files": True,
    "monitor_enabled": True,
    "debounce_ms": 120,          # 剪贴板变化后等待多久再读取（避开多格式连续写入）
    "max_text_kb": 2048,         # 超过此大小的文本不捕获
    "dedupe_window": 0,          # 与最近 N 条比对去重；0 = 不去重（每次复制都新增一条）
    "ignore_apps": [],           # 这些进程复制的不要
    "max_items_per_tab": 0,      # 每库上限，0 = 不限（要存上 G 就别限制）
    # 同一份剪贴板既有文本又有位图时（Excel 单元格、浏览器复制图片）如何取舍
    # text_first 更安全：截图工具通常只放位图，不受影响
    "capture_priority": "text_first",   # text_first | image_first

    # ---- 提示音 ----
    "sound_enabled": False,      # 每复制一条响一声
    "sound_file": "",            # 空 = 用系统默认通知音（见 sound.default_sound）

    # ---- 取用 ----
    "paste_mode": "direct",      # direct=回车直贴 / clipboard=只复制
    "hide_after_paste": False,    # 粘贴后是否隐藏界面；关闭时临时取消置顶让目标浮上来
    "restore_clipboard": True,   # 直贴后把原剪贴板还原
    "paste_delay_ms": 60,        # SetForegroundWindow 后等多久再发按键
    "compat_delay_ms": 0,        # 部分程序需要额外延迟

    # ---- 界面 ----
    "thumb_height": 64,
    "page_size": 300,            # 列表每页加载条数，滚动到底自动续          # 列表内缩略图高度（可调 40/64/96/160/240）
    "row_padding": 6,
    "font_family": "Microsoft YaHei UI",
    "font_size": 10,
    # 大爆炸窗口的词块字号（Ctrl+滚轮调，自动记住）
    "burst_font_size": 11,
    # 大爆炸下方文本框的字号（Ctrl+滚轮调，自动记住）
    "burst_text_font_size": 11,
    # 悬浮窗「文本」页的字号（Ctrl+滚轮调过后记住，0 = 跟随主字号）
    "peek_text_font_size": 0,
    # 大爆炸窗口上次的位置和大小（"x,y,w,h"，空 = 用默认）
    "burst_geometry": "",
    # 打开图片用哪个程序：空 = 系统默认看图工具；填 exe 全路径则用它
    "image_viewer_path": "",
    # 快捷选择浮窗固定后的尺寸（"宽,高"，空 = 用默认）
    "picker_size": "",
    # 就地粘贴菜单拖拽后的尺寸（"宽,高"，空 = 用默认）
    "paste_menu_size": "",
    "newest_on_top": True,
    # 复制到新内容后，列表是否自动把光标选中到最新的那条（关掉就一直停在原来的选中项）
    "auto_select_newest": True,
    # 精简模式：只留序号 + 标题（图片只留缩略图），
    # 不显示类型图标、来源程序、时间、分辨率
    "compact_mode": False,
    # 触发器总开关：关掉后所有触发器不再自动运行（手动「运行宏」仍可用）
    "triggers_enabled": True,
    "highlight_pasted": True,    # 刚取用（复制/粘贴）过的那一条标红
    "highlight_color": "#FF0000",
    # 取用一条之后，把它挪到列表最顶端（旧版 Clipdiary 会这么做）。
    # 关掉的话列表顺序就完全不动，只在原地标红。
    "move_copied_to_top": True,
    "window_w": 460,
    "window_h": 860,
    # 记住窗口位置/大小。x/y 存的是**外框**左上角（frameGeometry），
    # -1 表示还没记过。
    # 不用 Qt 的 saveGeometry()：窗口处于隐藏状态（Esc 收起、关到托盘）时
    # 它记的是客户区坐标，恢复时却按外框算，实测 y 会差一个标题栏高度（42px）。
    "remember_geometry": True,
    "window_x": -1,
    "window_y": -1,
    "window_maximized": False,
    "always_on_top": True,
    "close_to_tray": True,
    "tray_icon": True,

    # ---- 热键（RegisterHotKey 语法）----
    "hotkey_main": "ctrl+d",
    "hotkey_quick_prev": "ctrl+alt+comma",
    "hotkey_quick_next": "ctrl+alt+period",
    "hotkey_toggle_monitor": "",
    # 就地粘贴菜单：按热键在光标旁弹出最近几条 + 各片段库
    "hotkey_paste_menu": "shift+alt+a",
    # 把剪贴板里现在的内容当纯文本贴出去（去掉格式），旧版是 Ctrl+Shift+V
    "hotkey_paste_plain": "ctrl+shift+v",
    # 复制当前条目并直接打开大爆炸（拆字用）
    "hotkey_copy_burst": "ctrl+alt+b",
    "paste_menu_count": 10,     # 菜单里显示最近多少条历史（最多 36）
    "paste_menu_tabs_pos": "bottom",   # 片段库列在菜单底部 bottom / 顶部 top
    "paste_menu_anchor": "cursor",     # 弹在鼠标旁 cursor / 活动窗口边 window

    # ---- 编辑器 ----
    # 记住上次在编辑框里用的字体和字号，下次打开还是这个
    "editor_font_family": "Microsoft YaHei UI",
    "editor_font_size": 11,

    # ---- 预览 ----
    "preview_on_hover": True,
    "preview_hover_delay": 180,
    # 浮窗弹出后多久自动收起（秒）。0 = 不自动收，鼠标移开/滚动才收
    "preview_auto_hide_sec": 3,
    "preview_max_side": 900,
}


class Config:
    """dict-like 配置，set 时自动落盘。"""

    def __init__(self, path: Path = CONFIG_PATH):
        self.path = path
        self._data: dict[str, Any] = dict(DEFAULTS)
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            self.save()
            return
        try:
            raw = json.loads(self.path.read_text("utf-8"))
        except Exception:
            # 配置损坏时不要静默丢弃，改名留档
            try:
                self.path.rename(self.path.with_suffix(".broken.json"))
            except Exception:
                pass
            self.save()
            return
        for k, v in raw.items():
            if k in DEFAULTS:
                self._data[k] = v

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), "utf-8")
        os.replace(tmp, self.path)

    # dict 接口
    def __getitem__(self, k: str) -> Any:
        return self._data.get(k, DEFAULTS.get(k))

    def __setitem__(self, k: str, v: Any) -> None:
        self._data[k] = v
        self.save()

    def get(self, k: str, default: Any = None) -> Any:
        return self._data.get(k, DEFAULTS.get(k, default))

    def update(self, **kw: Any) -> None:
        self._data.update(kw)
        self.save()

    def as_dict(self) -> dict[str, Any]:
        return dict(self._data)


CONFIG = Config()
