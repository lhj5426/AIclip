"""ClipDesk 入口。

启动方式：
    双击 启动.bat          （日常用）
    python main.py         （带控制台，调试用）
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QLocale, Qt, QTimer, QTranslator
from PySide6.QtGui import QAction, QGuiApplication, QIcon, QPixmap, QPainter, QColor, QFont
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon

from app import storage
from app.clipboard import ClipboardWatcher
from app.config import CONFIG, DATA_DIR, LOG_PATH
from app.hotkey import HotkeyManager
from app.library import Library
from app.ui.main_window import MainWindow

SERVER_NAME = "ClipDesk-SingleInstance-7f3a"
# 重启脚本靠它找到当前实例，比按进程名杀靠谱（不会误杀别的 python）
PID_FILE = DATA_DIR / "clipdesk.pid"
# 重启脚本只负责放这个文件，程序看到后自己重启自己。
# 这样 BAT 不需要管理员权限（程序是用 ClipDesk.exe 提权跑的，
# 普通权限的 taskkill 根本结束不掉它）。
RESTART_FLAG = DATA_DIR / "restart.request"


def setup_logging() -> None:
    logging.basicConfig(
        filename=str(LOG_PATH),
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        encoding="utf-8",
    )
    def hook(exc_type, exc, tb):
        logging.error("未捕获异常:\n%s", "".join(traceback.format_exception(exc_type, exc, tb)))
        sys.__excepthook__(exc_type, exc, tb)
    sys.excepthook = hook


# 必须留一个模块级引用：Qt 拿的是 C++ 侧的指针，Python 端被回收就崩
_qt_msg_handler = None


def setup_qt_message_filter() -> None:
    """接管 Qt 自己的告警输出。

    无边框透明浮窗（预览气泡）每次调尺寸，Windows 都会修正 1~2 像素，
    Qt 就刷一行 QWindowsWindow::setGeometry，在控制台里看着像报错，
    其实毫无影响。这类提示直接丢掉，其余照旧转进 clipdesk.log。
    """
    from PySide6.QtCore import QtMsgType, qInstallMessageHandler

    def handler(mode, context, message: str) -> None:
        if "QWindowsWindow::setGeometry" in message:
            return
        if mode in (QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg):
            logging.error("Qt: %s", message)
        elif mode == QtMsgType.QtWarningMsg:
            logging.warning("Qt: %s", message)
        else:
            logging.info("Qt: %s", message)

    global _qt_msg_handler
    _qt_msg_handler = handler
    qInstallMessageHandler(_qt_msg_handler)


def make_icon() -> QIcon:
    """程序内生成图标，不依赖外部资源文件。"""
    pm = QPixmap(64, 64)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setBrush(QColor("#5B9BD5"))
    p.setPen(Qt.NoPen)
    p.drawRoundedRect(4, 8, 56, 48, 10, 10)
    p.setBrush(QColor("#FFFFFF"))
    p.drawRoundedRect(12, 4, 40, 14, 6, 6)
    p.setPen(QColor("#FFFFFF"))
    f = QFont("Segoe UI", 20, QFont.Bold)
    p.setFont(f)
    p.drawText(pm.rect().adjusted(0, 8, 0, 0), Qt.AlignCenter, "C")
    p.end()
    return QIcon(pm)


class App:
    def __init__(self, argv: list[str]):
        self.app = QApplication(argv)
        self.app.setApplicationName("AIclip")
        self.app.setQuitOnLastWindowClosed(False)
        self.app.setWindowIcon(make_icon())

        self.cfg = CONFIG
        self.library = Library(self.cfg)
        # 剪贴板捕获只写历史库；片段库是用户手动攒的，不该被自动写入
        self.watcher = ClipboardWatcher(self.library.history, self.cfg)
        # 捕获失败原来是完全静默的，出问题只能靠猜。记一行日志方便排查
        self.watcher.skipped.connect(
            lambda why: logging.info("剪贴板未捕获: %s", why))
        self.window = MainWindow(self.library, self.cfg, self.watcher)

        self._build_tray()
        self._build_hotkeys()
        self._start_server()

        self.watcher.start()
        self._trim_all()

        # jieba 首次加载词典要 3 秒左右，后台先热上，别等用户点「大爆炸」时才卡
        import threading

        from app import burst
        threading.Thread(target=burst.warmup, daemon=True).start()

        # 每秒看一眼「重启请求」标记文件（重启.bat 放的）
        self._restart_timer = QTimer(self.app)
        self._restart_timer.setInterval(1000)
        self._restart_timer.timeout.connect(self._check_restart)
        self._restart_timer.start()

    def _check_restart(self) -> None:
        if not RESTART_FLAG.exists():
            return
        try:
            RESTART_FLAG.unlink()
        except Exception:
            pass
        logging.info("收到重启请求，自我重启")
        exe = Path(sys.executable)
        pw = exe.with_name("pythonw.exe")
        if pw.exists():
            exe = pw          # 用 pythonw 起，避免弹控制台
        try:
            subprocess.Popen(
                [str(exe), str(ROOT / "main.py"), "--restart"],
                cwd=str(ROOT),
                creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
            )
        except Exception:
            logging.exception("自我重启失败")
            return
        self.quit()

    # ------------------------------------------------------------ 托盘
    def _build_tray(self) -> None:
        if not self.cfg["tray_icon"]:
            self.tray = None
            return
        self.tray = QSystemTrayIcon(make_icon(), self.app)
        self.tray.setToolTip("AIclip — 剪贴板")
        m = QMenu()
        a_open = QAction("打开主窗口", m)
        a_open.triggered.connect(self.show_window)
        a_mon = QAction("开关记录", m)
        a_mon.setCheckable(True)
        a_mon.setChecked(self.watcher.enabled)
        a_mon.triggered.connect(self._toggle_monitor)
        a_macro = QAction("触发器", m)
        a_macro.setCheckable(True)
        a_macro.setChecked(bool(self.cfg["triggers_enabled"]))
        a_macro.triggered.connect(self._toggle_macros)
        a_set = QAction("设置", m)
        a_set.triggered.connect(lambda: (self.show_window(), self.window.open_settings()))
        a_quit = QAction("退出", m)
        a_quit.triggered.connect(self.quit)
        m.addAction(a_open)
        m.addAction(a_mon)
        m.addAction(a_macro)
        m.addSeparator()
        m.addAction(a_set)
        m.addAction(a_quit)
        self.tray.setContextMenu(m)
        self.tray.activated.connect(self._tray_clicked)
        self.tray.show()
        self._tray_mon_action = a_mon
        self._tray_macro_action = a_macro
        # 主窗口菜单/工具栏切换监视时，托盘菜单里的勾也同步
        self.window.act_monitor.toggled.connect(a_mon.setChecked)
        rec = getattr(self.window, "act_record", None)
        if rec is not None:
            rec.toggled.connect(a_mon.setChecked)
        self.window.tray_icon = self.tray

    def _tray_clicked(self, reason) -> None:
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.show_window()

    def _toggle_monitor(self) -> None:
        on = not self.watcher.enabled
        self.watcher.set_enabled(on)
        if self.tray:
            self._tray_mon_action.setChecked(on)
        self.window.act_monitor.setChecked(on)

    def _toggle_macros(self) -> None:
        on = not bool(self.cfg["triggers_enabled"])
        self.window.set_triggers_enabled(on)
        if self.tray:
            self._tray_macro_action.setChecked(on)

    # ------------------------------------------------------------ 热键
    def _build_hotkeys(self) -> None:
        self.hotkeys = HotkeyManager(self.app)
        self.hotkeys.bind(self.window._native_hwnd())
        self.app.installNativeEventFilter(self.hotkeys)
        self.hotkeys.triggered.connect(self._on_hotkey)
        self._register_hotkeys()
        self.window.hotkey_manager = self.hotkeys
        # 设置里改完热键要能立刻生效，不用重启
        self.window.reload_hotkeys = self._register_hotkeys

    def _register_hotkeys(self) -> None:
        self.hotkeys.unregister_all()
        mapping = {
            "main": self.cfg["hotkey_main"],
            "quick_prev": self.cfg["hotkey_quick_prev"],
            "quick_next": self.cfg["hotkey_quick_next"],
            "toggle_monitor": self.cfg["hotkey_toggle_monitor"],
            "paste_menu": self.cfg["hotkey_paste_menu"],
            "paste_plain": self.cfg["hotkey_paste_plain"],
            "copy_burst": self.cfg["hotkey_copy_burst"],
        }
        failed = []
        for name, spec in mapping.items():
            if not spec:
                continue
            if not self.hotkeys.register(name, spec):
                failed.append(f"{name}={spec}")
        if failed:
            logging.warning("热键注册失败（可能被占用）: %s", ", ".join(failed))

    def _on_hotkey(self, name: str) -> None:
        logging.info("触发热键: %s", name)
        if name == "main":
            if self.window.isVisible():
                self.window.hide()
            else:
                self.show_window()
        elif name == "quick_prev":
            self.window.show_quick_picker(0)
        elif name == "quick_next":
            self.window.show_quick_picker(1)
        elif name == "toggle_monitor":
            self._toggle_monitor()
        elif name == "paste_menu":
            self.window.show_paste_menu()
        elif name == "paste_plain":
            self.window.paste_clipboard_plain()
        elif name == "copy_burst":
            self.window.copy_and_burst()

    # ------------------------------------------------------------ 单实例
    def _start_server(self) -> None:
        self.server = QLocalServer(self.app)
        self.server.newConnection.connect(self._on_new_conn)
        if self.server.listen(SERVER_NAME):
            return
        # 名字被占：一般是上一轮异常退出留下的残骸，清掉再听一次。
        # 注意不能无条件 removeServer —— 那样会把还活着的实例的锁抢走，
        # 结果两个实例都跑起来抢热键。
        QLocalServer.removeServer(SERVER_NAME)
        if not self.server.listen(SERVER_NAME):
            logging.warning("单实例通道启动失败，可能有另一个实例在运行")

    def _on_new_conn(self) -> None:
        sock = self.server.nextPendingConnection()
        if sock is None:
            return
        sock.readyRead.connect(lambda: sock.readAll())
        sock.disconnectFromServer()
        self.show_window()

    # ------------------------------------------------------------ 杂项
    def _trim_all(self) -> None:
        limit = int(self.cfg["max_items_per_tab"])
        if limit <= 0:
            return
        for name in self.library.names:
            db = self.library.db_of(name)
            try:
                # trim 会把被删条目的图片路径返回出来，不清理就是一堆孤儿文件
                storage.remove_files(db.trim(1, limit))
            except Exception:
                logging.exception("裁剪库 %s 失败", name)

    def show_window(self) -> None:
        self.window.show_window()

    def quit(self) -> None:
        try:
            self.hotkeys.unregister_all()
            self.window._save_geometry()
            self.watcher.stop()
            self.library.close_all()
        finally:
            try:
                PID_FILE.unlink(missing_ok=True)
            except Exception:
                pass
            if self.tray:
                self.tray.hide()
            self.app.quit()

    def run(self) -> int:
        # 把自己的 pid 写下来，重启脚本用它精确结束本进程
        try:
            PID_FILE.write_text(str(os.getpid()), encoding="ascii")
        except Exception:
            logging.exception("写 pid 文件失败")
        # 首次启动直接显示，之后静默到托盘
        if not (DATA_DIR / ".shown_once").exists():
            self.show_window()
            (DATA_DIR / ".shown_once").write_text("1")
        return self.app.exec()


def main() -> int:
    setup_logging()
    setup_qt_message_filter()

    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )

    # 自我重启：旧实例正在 quit，等它把单实例锁和热键放掉再继续，
    # 否则新实例会注册不到热键，还会跟旧实例抢同一个名字
    if "--restart" in sys.argv[1:]:
        for _ in range(100):
            p = QLocalSocket()
            p.connectToServer(SERVER_NAME)
            if not p.waitForConnected(50):
                break
            p.disconnectFromServer()
            time.sleep(0.1)
        time.sleep(0.3)

    # 单实例检查
    probe = QLocalSocket()
    probe.connectToServer(SERVER_NAME)
    if probe.waitForConnected(300):
        probe.write(b"show")
        probe.flush()
        probe.waitForBytesWritten(300)
        probe.disconnectFromServer()
        return 0

    try:
        app = App(sys.argv)
    except Exception:
        logging.exception("启动失败")
        raise
    return app.run()


if __name__ == "__main__":
    sys.exit(main())
