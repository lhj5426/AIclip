"""全局热键：RegisterHotKey + Qt 原生事件过滤。

不用 keyboard 库（要装 hook，杀软敏感），直接用系统 API，
零依赖且不会被输入法干扰。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt

from PySide6.QtCore import QAbstractNativeEventFilter, QObject, Signal

user32 = ctypes.WinDLL("user32", use_last_error=True)

WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

_MODS = {
    "ctrl": MOD_CONTROL, "control": MOD_CONTROL,
    "alt": MOD_ALT, "shift": MOD_SHIFT,
    "win": MOD_WIN, "meta": MOD_WIN, "super": MOD_WIN,
}

_VK_NAMED = {
    "space": 0x20, "enter": 0x0D, "return": 0x0D, "tab": 0x09,
    "esc": 0x1B, "escape": 0x1B, "backspace": 0x08, "delete": 0x2E,
    "insert": 0x2D, "home": 0x24, "end": 0x23,
    "pageup": 0x21, "pagedown": 0x22,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "comma": 0xBC, "period": 0xBE, "slash": 0xBF,
    "semicolon": 0xBA, "quote": 0xDE,
    "lbracket": 0xDB, "rbracket": 0xDD,
    "backslash": 0xDC, "minus": 0xBD, "equal": 0xBB,
    "grave": 0xC0,
}


# 符号直接写也能认：ctrl+/ 、ctrl+, 、ctrl+. 。
# 之前只认 slash / comma 这些单词，用户填 "/" 会解析失败、热键静默失效。
_VK_CHAR = {
    "/": 0xBF, "?": 0xBF,
    ",": 0xBC, "<": 0xBC,
    ".": 0xBE, ">": 0xBE,
    ";": 0xBA, ":": 0xBA,
    "'": 0xDE, '"': 0xDE,
    "[": 0xDB, "{": 0xDB,
    "]": 0xDD, "}": 0xDD,
    "\\": 0xDC, "|": 0xDC,
    "-": 0xBD, "_": 0xBD,
    "=": 0xBB, "`": 0xC0, "~": 0xC0,
}


def parse(spec: str) -> tuple[int, int] | None:
    """'ctrl+alt+d' -> (modifiers, vk)。无法解析返回 None。"""
    if not spec or not spec.strip():
        return None
    parts = [p.strip().lower() for p in spec.replace(" ", "").split("+") if p.strip()]
    if not parts:
        return None
    mods = MOD_NOREPEAT
    vk = 0
    for p in parts:
        if p in _MODS:
            mods |= _MODS[p]
            continue
        if p in _VK_NAMED:
            vk = _VK_NAMED[p]
            continue
        if p in _VK_CHAR:
            vk = _VK_CHAR[p]
            continue
        if len(p) == 1 and p.isalnum():
            vk = ord(p.upper())
            continue
        if p.startswith("f") and p[1:].isdigit():
            n = int(p[1:])
            if 1 <= n <= 24:
                vk = 0x70 + n - 1
                continue
        return None
    if not vk:
        return None
    return mods, vk


class HotkeyManager(QObject, QAbstractNativeEventFilter):
    triggered = Signal(str)          # 传出 action 名称

    def __init__(self, parent=None):
        QObject.__init__(self, parent)
        QAbstractNativeEventFilter.__init__(self)
        self._reg: dict[int, str] = {}
        self._next_id = 0xB000
        self._hwnd = 0

    def bind(self, hwnd: int) -> None:
        self._hwnd = int(hwnd)

    def register(self, name: str, spec: str) -> bool:
        parsed = parse(spec)
        if not parsed or not self._hwnd:
            return False
        mods, vk = parsed
        hid = self._next_id
        self._next_id += 1
        if not user32.RegisterHotKey(wt.HWND(self._hwnd), hid, mods, vk):
            # 可能被别的程序占用
            return False
        self._reg[hid] = name
        return True

    def unregister_name(self, name: str) -> None:
        """注销指定名字的热键（连续粘贴临时占用的 ctrl+v 等）。"""
        for hid, nm in list(self._reg.items()):
            if nm == name:
                try:
                    user32.UnregisterHotKey(wt.HWND(self._hwnd), hid)
                except Exception:
                    pass
                self._reg.pop(hid, None)

    def unregister_all(self) -> None:
        for hid in list(self._reg):
            user32.UnregisterHotKey(wt.HWND(self._hwnd), hid)
        self._reg.clear()

    def nativeEventFilter(self, event_type, message):
        try:
            msg = ctypes.cast(int(message), ctypes.POINTER(wt.MSG)).contents
        except Exception:
            return False, 0
        if msg.message == WM_HOTKEY:
            name = self._reg.get(int(msg.wParam))
            if name:
                self.triggered.emit(name)
                return True, 0
        return False, 0
