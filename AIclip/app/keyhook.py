"""低级键盘钩子：连续粘贴时处理 Ctrl+V。

思路照抄 Clibor：装一个全局低级键盘钩子（WH_KEYBOARD_LL），
在你按下 Ctrl+V 的那一刻，如果正在连续粘贴模式里，就先把下一条写进剪贴板，
然后把原始按键放行给目标窗口——目标窗口自己执行一次正常的 Ctrl+V。

不临时抢注 Ctrl+V 热键、不自己合成按键，所以不会出现
「打出一串 v」「自己合成的按键被自己拦住」这类问题。
"""
from __future__ import annotations

import ctypes
import logging
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WH_KEYBOARD_LL = 13
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
VK_CONTROL = 0x11
VK_V = 0x56
LLKHF_INJECTED = 0x10

LRESULT = ctypes.c_ssize_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE,
                                     wintypes.DWORD]
user32.SetWindowsHookExW.restype = wintypes.HHOOK
user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int,
                                  wintypes.WPARAM, wintypes.LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE


class LowLevelKeyHook:
    """只在连续粘贴期间启用；on_ctrl_v() 返回 True = 吞掉本次 Ctrl+V。"""

    def __init__(self, on_ctrl_v=None):
        self.on_ctrl_v = on_ctrl_v
        self._hook = None
        self._proc = None
        self._v_down = False

    @property
    def active(self) -> bool:
        return bool(self._hook)

    def start(self) -> bool:
        if self._hook:
            return True
        self._v_down = False
        self._proc = HOOKPROC(self._callback)
        h = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._proc,
                                      kernel32.GetModuleHandleW(None), 0)
        if not h:
            logging.warning("安装键盘钩子失败：%s", ctypes.get_last_error())
            self._proc = None
            return False
        self._hook = h
        return True

    def stop(self) -> None:
        if self._hook:
            try:
                user32.UnhookWindowsHookEx(self._hook)
            except Exception:
                pass
            self._hook = None
        self._proc = None
        self._v_down = False

    def _callback(self, nCode, wParam, lParam):
        if nCode == 0:
            try:
                kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                if kb.vkCode == VK_V and not (kb.flags & LLKHF_INJECTED):
                    if wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                        if self._v_down:
                            # 按住 V 不放产生的重复按下：吞掉，免得一下跳好多个
                            return 1
                        self._v_down = True
                        if ((user32.GetAsyncKeyState(VK_CONTROL) & 0x8000)
                                and self.on_ctrl_v is not None):
                            consume = False
                            try:
                                consume = bool(self.on_ctrl_v())
                            except Exception:
                                logging.exception("连续粘贴钩子回调出错")
                            if consume:
                                return 1
                            # 不拦：把这次真实的 Ctrl+V 放行给目标窗口
                            return user32.CallNextHookEx(None, nCode, wParam, lParam)
                    elif wParam in (WM_KEYUP, WM_SYSKEYUP):
                        self._v_down = False
            except Exception:
                logging.exception("键盘钩子回调出错")
        return user32.CallNextHookEx(None, nCode, wParam, lParam)
