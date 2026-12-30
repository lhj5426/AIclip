"""Win32 底层：取前台窗口信息、进程名、窗口标题。

不依赖 pywin32 / psutil，全部用 ctypes，避免多装包。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import os
import time

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_NAME_WIN32 = 0


def foreground_hwnd() -> int:
    return int(user32.GetForegroundWindow() or 0)


def window_title(hwnd: int) -> str:
    if not hwnd:
        return ""
    n = user32.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def window_pid(hwnd: int) -> int:
    pid = wt.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def process_path(pid: int) -> str:
    if not pid:
        return ""
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        size = wt.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        kernel32.CloseHandle(h)


def process_exe_by_name(name: str) -> str:
    """按进程名（不含 .exe，不区分大小写）找正在运行的进程 exe 完整路径。

    找不到返回空串。给列表按来源程序取图标用。
    """
    target = os.path.basename(str(name or "")).strip().lower()
    if target.endswith(".exe"):
        target = target[:-4]
    if not target:
        return ""

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wt.DWORD),
            ("cntUsage", wt.DWORD),
            ("th32ProcessID", wt.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wt.DWORD),
            ("cntThreads", wt.DWORD),
            ("th32ParentProcessID", wt.DWORD),
            ("pcPriClassBase", wt.LONG),
            ("dwFlags", wt.DWORD),
            ("szExeFile", wt.WCHAR * 260),
        ]

    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        k32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
        k32.Process32FirstW.restype = wt.BOOL
        k32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
        k32.Process32NextW.restype = wt.BOOL
        k32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
        k32.CloseHandle.restype = wt.BOOL
        k32.CloseHandle.argtypes = [ctypes.c_void_p]

        TH32CS_SNAPPROCESS = 0x00000002
        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        invalid = ctypes.c_void_p(-1).value
        if not snap or snap == invalid:
            return ""
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = k32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                base = str(entry.szExeFile).lower()
                if base.endswith(".exe"):
                    base = base[:-4]
                if base == target:
                    path = process_path(int(entry.th32ProcessID))
                    if path:
                        return path
                ok = k32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            k32.CloseHandle(snap)
    except Exception:
        pass
    return ""


def process_name(pid: int, strip_ext: bool = True) -> str:
    p = process_path(pid)
    if not p:
        return ""
    name = os.path.basename(p)
    if strip_ext:
        name = os.path.splitext(name)[0]
    return name


def foreground_info() -> tuple[str, str, int]:
    """返回 (进程名, 窗口标题, hwnd)。"""
    hwnd = foreground_hwnd()
    if not hwnd:
        return "", "", 0
    return process_name(window_pid(hwnd)), window_title(hwnd), hwnd


def window_rect(hwnd: int) -> tuple[int, int, int, int]:
    """窗口外框的屏幕坐标 (left, top, right, bottom)。"""
    if not is_window(hwnd):
        return (0, 0, 0, 0)
    r = wt.RECT()
    if not user32.GetWindowRect(wt.HWND(int(hwnd)), ctypes.byref(r)):
        return (0, 0, 0, 0)
    return (int(r.left), int(r.top), int(r.right), int(r.bottom))


def is_window(hwnd: int) -> bool:
    return bool(hwnd) and bool(user32.IsWindow(hwnd))


def show_window(hwnd: int) -> None:
    if not is_window(hwnd):
        return
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    user32.ShowWindow(hwnd, 5)      # SW_SHOW


def set_foreground(hwnd: int) -> bool:
    """强制把窗口提到前台。Windows 有前台锁，必要时用 AttachThreadInput 绕过。"""
    if not is_window(hwnd):
        return False
    fg = foreground_hwnd()
    if fg == hwnd:
        return True
    cur_tid = kernel32.GetCurrentThreadId()
    fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    attached = False
    try:
        if fg_tid and fg_tid != cur_tid:
            attached = bool(user32.AttachThreadInput(fg_tid, cur_tid, True))
        show_window(hwnd)
        user32.SetForegroundWindow(hwnd)
        user32.BringWindowToTop(hwnd)
    except Exception:
        pass
    finally:
        if attached:
            user32.AttachThreadInput(fg_tid, cur_tid, False)
    return foreground_hwnd() == hwnd


def flash(hwnd: int) -> None:
    if is_window(hwnd):
        user32.FlashWindow(hwnd, True)


# ------------------------------------------------------------------ 输入注入
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
VK_CONTROL = 0x11
VK_SHIFT = 0x10
VK_ALT = 0x12
VK_SHIFT = 0x10
VK_MENU = 0x12          # Alt
VK_LWIN = 0x5B
VK_RWIN = 0x5C
VK_INSERT = 0x2D
VK_V = 0x56
VK_C = 0x43


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wt.WORD),
        ("wScan", wt.WORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.POINTER(wt.ULONG)),
    ]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG),
        ("dy", wt.LONG),
        ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.POINTER(wt.ULONG)),
    ]


class _INPUTUNION(ctypes.Union):
    # 必须把 MOUSEINPUT 也列进来：Windows 按 union 里**最大**的成员算 INPUT 大小。
    # 只写 KEYBDINPUT 的话 64 位下 sizeof 是 32，而系统要求 40，
    # SendInput 会因为 cbSize 不对直接返回 0 —— 表现就是「按键发了但没反应」。
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wt.DWORD), ("u", _INPUTUNION)]


user32.SendInput.argtypes = [wt.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
user32.SendInput.restype = wt.UINT


def _key(vk: int, up: bool) -> _INPUT:
    inp = _INPUT()
    inp.type = INPUT_KEYBOARD
    inp.ki.wVk = vk
    inp.ki.wScan = 0
    inp.ki.dwFlags = KEYEVENTF_KEYUP if up else 0
    inp.ki.time = 0
    inp.ki.dwExtraInfo = None
    return inp


def send_ctrl_v(shift_insert: bool = False) -> int:
    """向当前前台窗口发 Ctrl+V（或 Shift+Insert），返回实际注入的事件数。"""
    seq: list[_INPUT] = []
    if shift_insert:
        seq += [_key(VK_SHIFT, False), _key(VK_INSERT, False),
                _key(VK_INSERT, True), _key(VK_SHIFT, True)]
    else:
        seq += [_key(VK_CONTROL, False), _key(VK_V, False),
                _key(VK_V, True), _key(VK_CONTROL, True)]
    arr = (_INPUT * len(seq))(*seq)
    return int(user32.SendInput(len(seq), arr, ctypes.sizeof(_INPUT)))


def send_ctrl_c() -> int:
    """向当前前台窗口发 Ctrl+C（复制它里面选中的内容），返回注入的事件数。"""
    seq = [_key(VK_CONTROL, False), _key(VK_C, False),
           _key(VK_C, True), _key(VK_CONTROL, True)]
    arr = (_INPUT * len(seq))(*seq)
    return int(user32.SendInput(len(seq), arr, ctypes.sizeof(_INPUT)))


def send_key_tap(vk: int) -> int:
    """只敲一下某个键（按下+抬起），不动修饰键。

    连续粘贴时用户自己按着 Ctrl，只需要补一个 V 的敲击，
    不能注入 Ctrl 的按下/抬起，否则会把用户按住的 Ctrl 弄失效、
    下一次再按 V 就打出字母 v。
    """
    seq = [_key(vk, False), _key(vk, True)]
    arr = (_INPUT * len(seq))(*seq)
    return int(user32.SendInput(len(seq), arr, ctypes.sizeof(_INPUT)))


def send_key_up(vk: int = VK_CONTROL) -> None:
    """释放可能卡住的修饰键。"""
    arr = (_INPUT * 1)(_key(vk, True))
    user32.SendInput(1, arr, ctypes.sizeof(_INPUT))


def cursor_pos() -> tuple[int, int]:
    pt = wt.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040

# 必须显式声明参数类型。否则 ctypes 按 32 位 int 传 HWND，
# 64 位下句柄被截断，SetWindowPos 静默失败——置顶点了没反应就是这个原因。
user32.SetWindowPos.argtypes = [
    wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint,
]
user32.SetWindowPos.restype = wt.BOOL
user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = wt.LONG
user32.SetForegroundWindow.argtypes = [wt.HWND]
user32.SetForegroundWindow.restype = wt.BOOL
user32.IsWindow.argtypes = [wt.HWND]
user32.IsWindow.restype = wt.BOOL
user32.GetForegroundWindow.restype = wt.HWND
user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
user32.GetWindowRect.restype = wt.BOOL
user32.GetWindowTextLengthW.argtypes = [wt.HWND]
user32.GetWindowTextW.argtypes = [wt.HWND, ctypes.c_wchar_p, ctypes.c_int]
user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
user32.IsIconic.argtypes = [wt.HWND]
user32.BringWindowToTop.argtypes = [wt.HWND]
user32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]

GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008


def set_topmost(hwnd: int, on: bool) -> bool:
    """切换置顶。返回是否真的成功。

    注意：不能用 Qt 的 setWindowFlags 做这件事——窗口已显示时它会销毁并
    重建原生窗口，hwnd 一变，RegisterHotKey 绑定的全局热键就全部失效了。
    SetWindowPos 只改 Z 序，窗口句柄保持不变。
    """
    hwnd = int(hwnd)
    if not hwnd or not is_window(hwnd):
        return False
    ok = user32.SetWindowPos(
        wt.HWND(hwnd),
        wt.HWND(HWND_TOPMOST if on else HWND_NOTOPMOST),
        0, 0, 0, 0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
    )
    # 回读扩展样式确认状态真的变了
    ex = user32.GetWindowLongW(wt.HWND(hwnd), GWL_EXSTYLE)
    now_top = bool(ex & WS_EX_TOPMOST)
    return bool(ok) and (now_top == on)


class _GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("flags", wt.DWORD),
        ("hwndActive", wt.HWND),
        ("hwndFocus", wt.HWND),
        ("hwndCapture", wt.HWND),
        ("hwndMenuOwner", wt.HWND),
        ("hwndMoveSize", wt.HWND),
        ("hwndCaret", wt.HWND),
        ("rcCaret", wt.RECT),
    ]


def focused_control(hwnd: int) -> int:
    """某个顶层窗口里当前有键盘焦点的那个子控件。

    用来「记住我原来是在哪个输入框里打字」——粘贴菜单一弹出来焦点就跑到
    我们自己身上了，等贴的时候得把焦点还回原来那个控件，
    否则 Ctrl+V 会打给整窗口（比如 DOpus 会当成往文件列表里粘文件）。
    """
    if not hwnd:
        return 0
    try:
        tid = user32.GetWindowThreadProcessId(wt.HWND(hwnd), None)
        gti = _GUITHREADINFO()
        gti.cbSize = ctypes.sizeof(_GUITHREADINFO)
        if user32.GetGUIThreadInfo(tid, ctypes.byref(gti)):
            return int(gti.hwndFocus or 0)
    except Exception:
        pass
    return 0


def belongs_to(ctrl: int, top: int) -> bool:
    """ctrl 是不是 top 这个窗口里的控件（同进程的另一窗口也算不上）。"""
    if not ctrl or not top:
        return False
    try:
        return int(user32.GetAncestor(wt.HWND(ctrl), 2)) == int(top)  # GA_ROOT
    except Exception:
        return False


def set_focus(ctrl: int) -> bool:
    """把键盘焦点还给指定控件。跨进程的 SetFocus 必须先 AttachThreadInput。"""
    if not ctrl or not is_window(ctrl):
        return False
    cur_tid = kernel32.GetCurrentThreadId()
    tgt_tid = user32.GetWindowThreadProcessId(wt.HWND(ctrl), None)
    attached = False
    try:
        if tgt_tid and tgt_tid != cur_tid:
            attached = bool(user32.AttachThreadInput(cur_tid, tgt_tid, True))
        user32.SetFocus(wt.HWND(ctrl))
        # 只能验证「自己线程的焦点」，attach 之后 GetFocus 才有效
        try:
            return int(user32.GetFocus() or 0) == int(ctrl)
        except Exception:
            return True
    except Exception:
        return False
    finally:
        if attached:
            user32.AttachThreadInput(cur_tid, tgt_tid, False)


WM_DROPFILES = 0x0233
GMEM_ZEROINIT = 0x0040


class _DROPFILES(ctypes.Structure):
    _fields_ = [
        ("pFiles", wt.DWORD),
        ("pt", wt.POINT),
        ("fNC", wt.BOOL),
        ("fWide", wt.BOOL),
    ]


def find_window_by_exe(exe_path: str) -> int:
    """找某个 exe 当前开着的可见窗口（按进程映像路径比对文件名）。"""
    target = os.path.basename(str(exe_path or "")).lower()
    if not target:
        return 0
    found: list[int] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def _cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        if user32.GetWindowTextLengthW(hwnd) <= 0:
            return True
        pid = wt.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        path = process_path(int(pid.value))
        if path and os.path.basename(path).lower() == target:
            found.append(int(hwnd))
            return False
        return True

    try:
        user32.EnumWindows(_cb, 0)
    except Exception:
        return 0
    return found[0] if found else 0


def shell_run(program: str, params: str = "") -> bool:
    """用 ShellExecuteW 启动程序，跟资源管理器/DOpus 里的启动方式一致。

    CreateProcess（subprocess）出来的是「直接子进程」，会继承我们的权限和
    工作目录；有些程序（XnViewMP）对这个敏感，会报 catalog 打不开。
    """
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    try:
        r = shell32.ShellExecuteW(None, "open", str(program),
                                  str(params) if params else None,
                                  os.path.dirname(str(program)) or None, 1)
        return int(r) > 32
    except Exception:
        return False


def short_path(path: str) -> str:
    """取 8.3 短路径（不含中文、空格）。

    有些看图软件（XnViewMP 等）命令行收中文路径会打不开自己的 catalog 之类，
    传短路径就正常。系统上没开短名时原样返回。
    """
    try:
        src = str(path)
        n = kernel32.GetShortPathNameW(src, None, 0)
        if n <= 0:
            return src
        buf = ctypes.create_unicode_buffer(n)
        if kernel32.GetShortPathNameW(src, buf, n) <= 0:
            return src
        return buf.value or src
    except Exception:
        return str(path)


def drop_files(hwnd: int, paths: list[str]) -> bool:
    """往目标窗口发 WM_DROPFILES，等于把文件「拖」进它里面。

    看图软件收到后一般是切到这张图（复用同一个窗口），而不是再开一个窗口。
    内存由接收方释放，这里不要 GlobalFree。
    """
    if not hwnd or not paths:
        return False
    try:
        raw = ("\0".join(paths) + "\0\0").encode("utf-16-le")
        head = _DROPFILES()
        head.pFiles = ctypes.sizeof(_DROPFILES)
        head.fWide = True
        size = ctypes.sizeof(_DROPFILES) + len(raw)
        h = kernel32.GlobalAlloc(GMEM_ZEROINIT, size)
        if not h:
            return False
        p = kernel32.GlobalLock(h)
        if not p:
            return False
        try:
            ctypes.memmove(p, ctypes.byref(head), ctypes.sizeof(_DROPFILES))
            ctypes.memmove(p + ctypes.sizeof(_DROPFILES), raw, len(raw))
        finally:
            kernel32.GlobalUnlock(h)
        user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        user32.PostMessageW.restype = wt.BOOL
        ok = bool(user32.PostMessageW(wt.HWND(hwnd), WM_DROPFILES,
                                      wt.WPARAM(h), 0))
        if not ok:
            # 5 = 拒绝访问（UIPI：对方进程权限比我们高，消息被系统拦掉）
            logging.warning("WM_DROPFILES 发送失败 hwnd=0x%X err=%s",
                            hwnd, ctypes.get_last_error())
        return ok
    except Exception:
        return False


def is_topmost(hwnd: int) -> bool:
    hwnd = int(hwnd)
    if not hwnd or not is_window(hwnd):
        return False
    return bool(user32.GetWindowLongW(wt.HWND(hwnd), GWL_EXSTYLE) & WS_EX_TOPMOST)


# ---------------------------------------------------------------- 剪贴板原生读取
_CF_TEXT = 1
_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002


def clipboard_text() -> str:
    """直接读 Win32 剪贴板的文本，绕过 Qt 的格式映射。

    有些 .NET 程序（比如音速启动）只放一个 `System.String`，Qt 的
    QMimeData 能列出 text/plain 却取不到内容，`md.text()` 是空的。
    这里按 CF_UNICODETEXT -> CF_TEXT 直接拿原始数据兜底。
    """
    user32.OpenClipboard.argtypes = [wt.HWND]
    user32.OpenClipboard.restype = wt.BOOL
    user32.GetClipboardData.argtypes = [wt.UINT]
    user32.GetClipboardData.restype = wt.HANDLE
    user32.IsClipboardFormatAvailable.argtypes = [wt.UINT]
    user32.IsClipboardFormatAvailable.restype = wt.BOOL
    kernel32.GlobalLock.argtypes = [wt.HANDLE]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wt.HANDLE]

    ok = False
    for _ in range(10):
        if user32.OpenClipboard(None):
            ok = True
            break
        time.sleep(0.01)
    if not ok:
        return ""
    try:
        if user32.IsClipboardFormatAvailable(_CF_UNICODETEXT):
            h = user32.GetClipboardData(_CF_UNICODETEXT)
            p = kernel32.GlobalLock(h) if h else None
            if p:
                try:
                    return ctypes.wstring_at(p)
                finally:
                    kernel32.GlobalUnlock(h)
        if user32.IsClipboardFormatAvailable(_CF_TEXT):
            h = user32.GetClipboardData(_CF_TEXT)
            p = kernel32.GlobalLock(h) if h else None
            if p:
                try:
                    raw = ctypes.string_at(p)
                finally:
                    kernel32.GlobalUnlock(h)
                for enc in ("gbk", "utf-8", "mbcs"):
                    try:
                        return raw.decode(enc)
                    except Exception:
                        continue
    except Exception:
        return ""
    finally:
        user32.CloseClipboard()
    return ""


def set_clipboard_text(text: str) -> bool:
    """直接把文本写进 Win32 剪贴板（CF_UNICODETEXT）。

    有些时候 QClipboard.setText 会静默失败（剪贴板被别的程序占着、
    或者 Qt 自己正处在 clipboard 重试状态），日志里会出现
    「Retrying to obtain clipboard.」。这里走原生接口，成败都明确返回。
    """
    user32.OpenClipboard.argtypes = [wt.HWND]
    user32.OpenClipboard.restype = wt.BOOL
    user32.EmptyClipboard.restype = wt.BOOL
    user32.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]
    user32.SetClipboardData.restype = wt.HANDLE
    kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wt.HANDLE
    kernel32.GlobalLock.argtypes = [wt.HANDLE]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wt.HANDLE]

    data = (text or "").encode("utf-16-le") + b"\x00\x00"
    ok = False
    for _ in range(10):
        if user32.OpenClipboard(None):
            ok = True
            break
        time.sleep(0.01)
    if not ok:
        return False
    try:
        if not user32.EmptyClipboard():
            return False
        h = kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(data))
        if not h:
            return False
        p = kernel32.GlobalLock(h)
        if not p:
            return False
        try:
            ctypes.memmove(p, data, len(data))
        finally:
            kernel32.GlobalUnlock(h)
        # 成功时剪贴板接管这块内存，不能再自己释放
        return bool(user32.SetClipboardData(_CF_UNICODETEXT, h))
    except Exception:
        return False
    finally:
        user32.CloseClipboard()


def window_class(hwnd: int) -> str:
    """窗口类名（比如 CabinetWClass、Chrome_WidgetWin_1）。"""
    if not hwnd:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(wt.HWND(hwnd), buf, 256)
        return buf.value or ""
    except Exception:
        return ""


class _UNICODE_STRING(ctypes.Structure):
    _fields_ = [
        ("Length", wt.USHORT),
        ("MaximumLength", wt.USHORT),
        ("Buffer", ctypes.c_void_p),
    ]


def process_cmdline(pid: int) -> str:
    """取进程命令行（Win8.1+ 用 NtQueryInformationProcess）。拿不到返回空串。"""
    if not pid:
        return ""
    try:
        ntdll = ctypes.WinDLL("ntdll")
        h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return ""
        try:
            size_needed = wt.ULONG(0)
            ntdll.NtQueryInformationProcess.argtypes = [
                wt.HANDLE, wt.ULONG, ctypes.c_void_p, wt.ULONG, ctypes.c_void_p]
            ntdll.NtQueryInformationProcess.restype = wt.LONG
            # 先问需要多大（ProcessCommandLineInformation = 60）
            ntdll.NtQueryInformationProcess(wt.HANDLE(h), 60, None, 0,
                                            ctypes.byref(size_needed))
            n = max(int(size_needed.value or 0) + 64, 4096)
            buf = ctypes.create_string_buffer(n)
            status = ntdll.NtQueryInformationProcess(
                wt.HANDLE(h), 60, buf, n, ctypes.byref(size_needed))
            if status != 0:
                return ""
            us = ctypes.cast(buf, ctypes.POINTER(_UNICODE_STRING)).contents
            if not us.Buffer or not us.Length:
                return ""
            return ctypes.wstring_at(us.Buffer, int(us.Length) // 2)
        finally:
            kernel32.CloseHandle(h)
    except Exception:
        return ""


def _vk_table() -> dict:
    table = {
        "ctrl": 0x11, "control": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B,
        "enter": 0x0D, "tab": 0x09, "esc": 0x1B, "escape": 0x1B, "space": 0x20,
        "backspace": 0x08, "delete": 0x2E, "del": 0x2E, "insert": 0x2D,
        "home": 0x24, "end": 0x23, "left": 0x25, "up": 0x26,
        "right": 0x27, "down": 0x28, "comma": 0xBC, "period": 0xBE,
    }
    for ch in "abcdefghijklmnopqrstuvwxyz":
        table[ch] = ord(ch.upper())
    for ch in "0123456789":
        table[ch] = ord(ch)
    for i in range(1, 13):
        table["f%d" % i] = 0x6F + i
    return table


_VK_BY_NAME = _vk_table()


def send_hotkey(combo: str) -> bool:
    """向前台程序发一个组合键，例如 ctrl+v、ctrl+shift+s、enter。"""
    parts = [p.strip().lower() for p in str(combo or "").replace(" ", "").split("+")]
    parts = [p for p in parts if p]
    if not parts:
        return False
    vks = []
    for p in parts:
        vk = _VK_BY_NAME.get(p)
        if vk is None:
            return False
        vks.append(vk)
    try:
        seq = [_key(v, False) for v in vks] + [_key(v, True) for v in reversed(vks)]
        arr = (_INPUT * len(seq))(*seq)
        return int(user32.SendInput(len(seq), arr, ctypes.sizeof(_INPUT))) > 0
    except Exception:
        return False


class _POINT(ctypes.Structure):
    _fields_ = [("x", wt.LONG), ("y", wt.LONG)]


def cursor_window_hwnd() -> int:
    """鼠标指针下方的顶层窗口（拖准星取窗口用）。"""
    try:
        pt = _POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        hwnd = user32.WindowFromPoint(pt)
        if not hwnd:
            return 0
        root = user32.GetAncestor(wt.HWND(hwnd), 2)
        return int(root or hwnd)
    except Exception:
        return 0


def list_process_windows() -> list:
    """枚举可见有标题的顶层窗口：[(exe名, pid, 标题, exe全路径)]，按进程名去重。"""
    out = []
    seen = {}
    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def _cb(hwnd, _lp):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            pid = wt.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            p = process_path(int(pid.value))
            name = os.path.basename(p) if p else ""
            if name and name.lower() not in seen:
                seen[name.lower()] = True
                buf = ctypes.create_unicode_buffer(n + 2)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                out.append((name, int(pid.value), buf.value, p))
        except Exception:
            pass

        return True

    try:
        user32.EnumWindows(_cb, 0)
    except Exception:
        pass
    out.sort(key=lambda x: x[0].lower())
    return out
