"""选中条目时在旁边弹出的信息预览浮窗。

参考 Clipdiary 的 tooltip：鼠标选中哪条，就在列表侧边显示这条的
缩略图 / 文本摘要 + 来源程序、窗口标题、时间、尺寸等元信息。
用 Qt.ToolTip 窗口类型 + WA_ShowWithoutActivating，不抢焦点、不打断键盘操作。

视觉上是「透明外层 + 圆角卡片 + 投影」三层结构：
Qt 的 QWidget 默认不绘制 stylesheet 里的背景和边框（除非开
WA_StyledBackground），直接给顶层窗口写 border 是画不出来的，
所以边框和圆角必须落在内层 QFrame 上。
"""
from __future__ import annotations

import json
import time

from PySide6.QtCore import QPoint, QRect, Qt, QTimer
from PySide6.QtGui import (
    QColor, QCursor, QFont, QGuiApplication, QImageReader, QPixmap, QTextDocument,
)
from PySide6.QtWidgets import QFrame, QLabel, QVBoxLayout, QWidget

from ..config import CONFIG, Config
from ..db import KIND_FILES, KIND_IMAGE, Item
from ..storage import abs_path

MAX_CARD_W = 420        # 卡片本体宽度（不含投影留白）
MAX_TEXT_CHARS = 900
IMG_SCREEN_RATIO = 0.85   # 原图最多占屏幕可用区域的 85%
PAD_X, PAD_Y = 11, 9     # 卡片内边距（与 QVBoxLayout 里保持一致）
SHADOW = 0               # 不用投影留白：透明窗口才会不刷新（见 __init__）
INNER_SPACING = 7


class ItemPeek(QWidget):
    def __init__(self, cfg: Config = CONFIG):
        super().__init__(None, Qt.ToolTip | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        # 不要 WA_TranslucentBackground：实测透明分层窗口换「同尺寸」条目时
        # Windows 合成器不刷新，画面一直停在上一张（repaint、挪 1px 都碰运气）。
        # 改成不透明白底窗，每次换内容都正常刷新；代价是没有圆角和投影。
        self.setAutoFillBackground(True)
        self.setStyleSheet("background:#FFFFFF;")
        self.cfg = cfg
        self._item: Item | None = None
        self._cache_key: tuple | None = None
        self._cache_pm: QPixmap | None = None

        # 到点自动收起。每次换条目都重新计时，按住方向键连翻不会中途消失
        self._auto_hide = QTimer(self)
        self._auto_hide.setSingleShot(True)
        self._auto_hide.timeout.connect(self.hide_peek)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(SHADOW, SHADOW, SHADOW, SHADOW)
        outer.setSpacing(0)

        # ---- 卡片本体：白底 + 深灰细边框 + 圆角
        self.card = QFrame()
        self.card.setObjectName("peekCard")
        self.card.setStyleSheet(
            "#peekCard{"
            "background:#FFFFFF;"
            "border:1px solid #7E8B99;"
            "}"
        )

        inner = QVBoxLayout(self.card)
        inner.setContentsMargins(11, 9, 11, 9)
        inner.setSpacing(7)

        self.lbl_img = QLabel()
        self.lbl_img.setAlignment(Qt.AlignCenter)
        self.lbl_img.setStyleSheet("background:transparent;border:none;")
        self.lbl_img.hide()

        self.lbl_text = QLabel()
        self.lbl_text.setWordWrap(True)
        self.lbl_text.setTextFormat(Qt.RichText)
        self.lbl_text.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self.lbl_text.setStyleSheet("background:transparent;border:none;")
        self.lbl_text.setFont(QFont(cfg["font_family"], max(8, int(cfg["font_size"]) - 1)))

        # 顺序：说明文字在上、图片在下。文本条目只有 lbl_text（隐藏图片控件），
        # 图片条目以前把图片放在最上面，元信息被挤到下面，跟文本条目不一致
        inner.addWidget(self.lbl_text)
        inner.addWidget(self.lbl_img)
        outer.addWidget(self.card)

    # ------------------------------------------------------------ 内容
    def _meta_html(self, item: Item) -> str:
        rows = [f"<b>{_esc(item.kind_label)}</b>"
                + (f" &nbsp; {item.img_w}×{item.img_h}" if item.kind == KIND_IMAGE else "")]
        if item.id:
            rows.append(f"ID：<b>{item.id}</b>")
        if item.src_app:
            rows.append(f"来源程序：<b>{_esc(item.src_app)}</b>")
        if item.src_title:
            rows.append(f"窗口标题：{_esc(item.src_title[:80])}")
        # 顶部「当前剪贴板」条传进来的临时条目没有入库时间，不显示这行
        if item.created > 0:
            rows.append("创建时间：" + time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(item.created)))
        return "<br>".join(rows)

    @staticmethod
    def _screen_area() -> QRect:
        scr = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        return scr.availableGeometry()

    def _avail_width(self, host: QRect | None) -> int:
        """浮窗能用的最大宽度：优先取主窗口外侧的剩余空间。

        这样图片再大也不会宽到没处放，最后被迫压在软件界面上。
        """
        area = self._screen_area()
        cap = int(area.width() * IMG_SCREEN_RATIO) - 60
        if host is None:
            return cap
        # 扣掉卡片内边距(11*2)、投影留白(16*2)和间隙
        chrome = 22 + SHADOW * 2
        right_space = area.right() - host.right() - 6 - chrome
        left_space = host.left() - 6 - area.left() - chrome
        best = max(right_space, left_space)
        return max(240, min(best, cap))

    def _load_original(self, item: Item, max_w: int | None = None) -> QPixmap:
        """解码原图。只有超出屏幕才缩放，而且是在**解码阶段**就缩，
        避免把 4K 图整张读进内存再缩（那样每次选中都要几百毫秒）。"""
        key = (item.id, max_w)
        if key == self._cache_key and self._cache_pm is not None:
            return self._cache_pm

        path = abs_path(item.img_path)
        pm = QPixmap()
        if path.exists():
            area = self._screen_area()
            # 宽：不超过主窗口外侧的可用空间；高：扣掉元信息，别顶出屏幕
            limit_w = max(200, max_w if max_w else int(area.width() * IMG_SCREEN_RATIO) - 60)
            max_h = max(200, int(area.height() * IMG_SCREEN_RATIO) - 160)
            reader = QImageReader(str(path))
            reader.setAutoTransform(True)
            sz = reader.size()
            if sz.isValid() and (sz.width() > limit_w or sz.height() > max_h):
                reader.setScaledSize(sz.scaled(limit_w, max_h, Qt.KeepAspectRatio))
            img = reader.read()
            if not img.isNull():
                pm = QPixmap.fromImage(img)
        self._cache_key = key
        self._cache_pm = pm
        return pm

    def show_item(self, item: Item, anchor: QRect, host: QRect | None = None,
                  pixmap: QPixmap | None = None) -> None:
        """显示条目预览。

        pixmap 用于顶部「当前剪贴板」条：剪贴板里的图还没落盘、没有
        文件路径可读，直接把内存里的图交进来。
        """
        self._item = item
        meta = self._meta_html(item)

        if item.kind == KIND_IMAGE and (pixmap is not None or item.img_path):
            # 显示原图：比屏幕大就等比缩进屏幕，比屏幕小就按原尺寸 1:1 显示
            pm = pixmap if pixmap is not None else self._load_original(
                item, self._avail_width(host))
            if pixmap is not None and not pm.isNull():
                # 剪贴板里的图没经过 QImageReader，缩放得自己来，别顶出屏幕
                area = self._screen_area()
                limit_w = max(200, self._avail_width(host))
                max_h = max(200, int(area.height() * IMG_SCREEN_RATIO) - 160)
                if pm.width() > limit_w or pm.height() > max_h:
                    pm = pm.scaled(limit_w, max_h, Qt.KeepAspectRatio,
                                   Qt.SmoothTransformation)
            if not pm.isNull():
                self.lbl_img.setPixmap(pm)
                self.lbl_img.setFixedSize(pm.size())
                self.lbl_img.show()
            else:
                pm = QPixmap()
                self.lbl_img.hide()
            body = ""
        else:
            pm = QPixmap()
            self.lbl_img.hide()
            if item.kind == KIND_FILES:
                try:
                    files = json.loads(item.content or "[]")
                except Exception:
                    files = []
                body = "<br>".join(_esc(f) for f in files[:8])
                if len(files) > 8:
                    body += f"<br><i>… 另有 {len(files) - 8} 个</i>"
            else:
                txt = item.content or item.title
                if len(txt) > MAX_TEXT_CHARS:
                    txt = txt[:MAX_TEXT_CHARS] + "…"
                body = _esc(txt).replace("\n", "<br>")

        sep = "<hr style='border:none;border-top:1px solid #E3E6EA;margin:7px 0;'>"
        if body:
            self.lbl_text.setText(f"{meta}{sep}{body}")
        elif item.kind == KIND_IMAGE and not pm.isNull():
            # 图片跟在元信息下面，也留一条分隔线，结构跟文本条目一致
            self.lbl_text.setText(f"{meta}{sep}")
        else:
            self.lbl_text.setText(meta)
        self.lbl_text.setMaximumWidth(MAX_CARD_W - 24)

        # 尺寸必须自己算，不能交给 layout.sizeHint()：
        # wordWrap 的 QLabel 在布局里给出的高度极不可靠（会被撑成整屏），
        # 隐藏的图片控件也会残留影响。这里按内容逐项累加。
        self._resize_to_content(pm if item.kind == KIND_IMAGE else None,
                                self._avail_width(host))
        self._place(anchor, host)
        self.show()
        self._restart_auto_hide()

    def _restart_auto_hide(self) -> None:
        """按配置重新计时；0 或负数表示不自动收。"""
        try:
            sec = int(self.cfg["preview_auto_hide_sec"] or 0)
        except (TypeError, ValueError):
            sec = 0
        if sec > 0:
            self._auto_hide.start(sec * 1000)
        else:
            self._auto_hide.stop()

    # ------------------------------------------------------------ 定位
    def _text_height(self, width: int) -> int:
        """用 QTextDocument 精确算富文本在给定宽度下的高度。

        不能用 QLabel.sizeHint()/height()：QLabel 的 wordWrap 高度依赖父布局，
        刚切换条目时拿到的还是上一条的旧高度，导致卡片尺寸串味。
        """
        doc = QTextDocument()
        doc.setDocumentMargin(0)
        doc.setDefaultFont(self.lbl_text.font())
        doc.setTextWidth(width)
        doc.setHtml(self.lbl_text.text())
        return int(doc.size().height()) + 6

    def _resize_to_content(self, pm, avail_w: int = 0) -> None:
        """按内容显式计算窗口尺寸。"""
        text_w = MAX_CARD_W - PAD_X * 2
        if avail_w:
            # 屏幕窄时收窄卡片，保证能塞进主窗口外侧
            text_w = min(text_w, max(180, avail_w - PAD_X * 2))
        text_h = self._text_height(text_w)
        # 宽高都必须钉死。只钉宽度的话，QVBoxLayout 会把 QLabel 纵向拉满，
        # 文字在中间垂直居中，看起来就是「一大片空白卡片」
        self.lbl_text.setFixedSize(text_w, text_h)

        if pm is not None and not pm.isNull():
            content_w = max(pm.width(), text_w)
            content_h = pm.height() + INNER_SPACING + text_h
        else:
            content_w = text_w
            content_h = text_h

        # 必须用 setFixedSize：普通 resize 会被布局的尺寸约束顶回去，
        # 导致切到短内容时卡片仍保持上一条的大尺寸
        self.setFixedSize(
            content_w + PAD_X * 2 + SHADOW * 2,
            content_h + PAD_Y * 2 + SHADOW * 2,
        )

    def _place(self, anchor: QRect, host: QRect | None = None) -> None:
        """浮窗贴在**主窗口外侧**，不压住软件界面。

        不能贴条目：条目本身就在窗口里，贴条目等于必然覆盖窗口。
        所以以主窗口边框为基准，优先放右边外侧，右边不够放左边外侧，
        两边都塞不下（窗口几乎占满屏宽）才退回贴条目。
        """
        scr = QGuiApplication.screenAt(anchor.center()) or QGuiApplication.primaryScreen()
        area = scr.availableGeometry()
        card_w = self.width() - SHADOW * 2
        card_h = self.height() - SHADOW * 2
        gap = 6

        x = None
        if host is not None:
            right_x = host.right() + gap
            if right_x + card_w <= area.right():
                x = right_x
            else:
                left_x = host.left() - card_w - gap
                if left_x >= area.left():
                    x = left_x

        if x is None:
            # 兜底：窗口太宽，只能贴在条目旁并夹进屏幕
            x = anchor.right() + 10
            if x + card_w > area.right():
                x = anchor.left() - card_w - 10

        y = anchor.top()
        if y + card_h > area.bottom():
            y = area.bottom() - card_h - 4

        x = max(area.left() + 2, min(x, area.right() - card_w - 2))
        y = max(area.top() + 2, min(y, area.bottom() - card_h - 2))
        self.move(QPoint(x - SHADOW, y - SHADOW))

    def hide_peek(self) -> None:
        self._item = None
        self._auto_hide.stop()
        self.hide()

    def hideEvent(self, e) -> None:
        super().hideEvent(e)
        # 预览图不常驻：常驻程序挂着最后一张大图纯属浪费
        self._cache_pm = None
        self._cache_key = None
        self.lbl_img.clear()


def _esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
