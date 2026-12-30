"""列表绘制。

图片行用垂直三段布局：

    444×163                    ← 分辨率
    ┌──────────────┐
    │   缩略图      │           ← 按 thumb_height 缩放，宽度不超出列表
    └──────────────┘
    来自 WorkBuddyAI · 10-27 10:41   ← 来源 + 时间

之前是「缩略图在左、文字在右」的并排结构，缩略图只能占 46% 宽度，
找图时看不清内容。改成上下堆叠后缩略图能占满行宽。

文本 / 文件行仍是紧凑的左右结构（图标 + 标题 + 副标题）。
"""
from __future__ import annotations

import os

from PySide6.QtCore import QFileInfo, QRect, QRectF, QSize, Qt
from PySide6.QtGui import (
    QBrush, QColor, QFont, QFontMetrics, QPainter, QPen, QPixmap,
)
from PySide6.QtWidgets import (
    QFileIconProvider, QStyle, QStyledItemDelegate, QStyleOptionViewItem,
)

from ..colors import color_of_text
from ..config import CONFIG, Config
from ..db import KIND_FILES, KIND_FOLDER, KIND_IMAGE, KIND_TEXT, Item
from .. import winutil
from ..storage import abs_path

ROLE_ITEM = Qt.UserRole + 1

TEXT_ROW_H = 48
GAP = 4                     # 图片行三段的间距
# 卡片样式：条目之间留缝，画成圆角卡片
CARD_MX = 5                 # 卡片左右外边距
CARD_MY = 2                 # 卡片上下外边距（行间距 = 2 * CARD_MY）
CARD_R = 6                  # 圆角半径
CARD_GAP_BG = QColor("#E9EDF2")   # 卡片之间的底色
STAR_COLOR = QColor("#E8A33D")

# 列表左侧的行号（纯显示，按当前列表可见行从 1 开始，所有条目都编号）
SLOT_W = 16                 # 行号最小宽度（实际按当前列表最大行号位数动态放宽）
SLOT_GAP = 4
SLOT_COLOR = QColor("#0000FF")      # 序号：纯蓝

# 选中行：整行 #0078D7 底 + 文字反白（Windows 主题蓝）
SEL_BG = QColor("#0078D7")
SEL_FG = QColor("#FFFFFF")
SEL_SUB = QColor("#CFE0F5")         # 选中时的副标题（浅白蓝，别用纯白抢主标题）

TEXT_ROW_COMPACT_H = 32     # 精简模式下文本行的高度
TREE_INDENT = 14            # 树形每层缩进宽度

# 「刚取用过的那一条」用亮红标出来（旧版 Clipdiary 就是这个做法：
# 只有最后复制的那条是红的，不是所有用过的都红）
COPIED_COLOR = QColor("#FF0000")

# 宏/触发器生成的条目：整行橙底，跟人手工复制的白底区分开
MACRO_BG = QColor("#FF7300")
# 宏生成的条目被取用后文字颜色：红字在橙底上看不清，换成极浅青白
MACRO_COPIED_COLOR = QColor("#F0FFFF")


class ItemDelegate(QStyledItemDelegate):
    def __init__(self, cfg: Config = CONFIG, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._pix: dict[str, QPixmap] = {}
        self._pix_order: list[str] = []
        self._max_pix = 200      # 缩略图内存缓存条数上限（大量截图场景防抖）
        self._font_key = None
        # 取用过的条目集合，元素是 (库名, id)。**只累加不清空**：
        # 旧版 Clipdiary 就是这样，用过的条目一直标红，不是只标最后一条。
        self.copied_keys: set[tuple[str, int]] = set()
        # 连续粘贴：锚点条目 id + 颜色（后进先出绿 / 先进先出紫）、已贴进度色
        self.seq_anchor_id = 0
        self.seq_anchor_color: QColor | None = None
        self.seq_progress_ids: set[int] = set()
        # 来源程序图标缓存：进程名 -> QPixmap（找不到就是 None）
        self._app_icon_cache: dict[str, QPixmap | None] = {}

    # ------------------------------------------------------------ 已取用标记
    def mark_copied(self, items) -> None:
        """把条目加进「用过」集合（累加，不覆盖）。传空 = 什么都不做。"""
        if isinstance(items, Item):
            items = [items]
        for it in items or []:
            self.copied_keys.add((it.db_file, it.id))

    def clear_copied(self) -> None:
        self.copied_keys.clear()

    # ------------------------------------------------------------ 连续粘贴标记
    def mark_sequence(self, anchor_id: int, color) -> None:
        self.seq_anchor_id = int(anchor_id or 0)
        self.seq_anchor_color = QColor(color) if color else None
        self.seq_progress_ids = set()

    def mark_sequence_progress(self, item_id: int) -> None:
        iid = int(item_id or 0)
        if iid:
            self.seq_progress_ids.add(iid)

    def clear_sequence(self) -> None:
        self.seq_anchor_id = 0
        self.seq_anchor_color = None
        self.seq_progress_ids.clear()

    def _seq_colored(self, item: Item | None) -> bool:
        if item is None or not item.id:
            return False
        iid = int(item.id)
        return (iid in self.seq_progress_ids
                or (self.seq_anchor_color is not None
                    and iid == int(self.seq_anchor_id)))

    # ------------------------------------------------------------ 来源程序图标
    def _app_icon(self, app: str) -> QPixmap | None:
        """取来源程序的图标（按进程名找正在运行的 exe，读它的图标）。"""
        key = os.path.basename(str(app or "").strip()).lower()
        if key.endswith(".exe"):
            key = key[:-4]
        if not key:
            return None
        if key in self._app_icon_cache:
            return self._app_icon_cache[key]
        pm: QPixmap | None = None
        try:
            path = winutil.process_exe_by_name(key)
            if path:
                icon = QFileIconProvider().icon(QFileInfo(path))
                if not icon.isNull():
                    pm = icon.pixmap(24, 24)
                    if pm.isNull():
                        pm = None
        except Exception:
            pm = None
        self._app_icon_cache[key] = pm
        return pm

    # ------------------------------------------------------------ 字体
    def _fonts(self):
        """缓存字体与度量，sizeHint 每行都会被调用，不能每次重建。"""
        key = (self.cfg["font_family"], int(self.cfg["font_size"]))
        if key != self._font_key:
            self._title_font = QFont(key[0], key[1])
            self._sub_font = QFont(key[0], max(7, key[1] - 2))
            self._fm_t = QFontMetrics(self._title_font)
            self._fm_s = QFontMetrics(self._sub_font)
            self._font_key = key
        return self._title_font, self._sub_font, self._fm_t, self._fm_s

    # ------------------------------------------------------------ 尺寸
    def _thumb_h(self) -> int:
        return int(self.cfg["thumb_height"])

    def _is_image_row(self, item: Item | None) -> bool:
        return item is not None and item.kind == KIND_IMAGE and bool(item.thumb_path)

    def _row_height(self, item: Item | None) -> int:
        pad = int(self.cfg["row_padding"])
        unit = self.text_row_height()
        if self.cfg["compact_mode"]:
            # 精简模式没有副标题那两行，图片行只剩缩略图
            if self._is_image_row(item):
                return pad * 2 + self._thumb_h() + CARD_MY * 2
            return unit
        if self._is_image_row(item):
            # 分辨率挪到下面那行去了，这里只剩缩略图 + 一行说明
            # 不再向上取整到文本行高整数倍，否则多出来的空白全堆在底部
            _, _, _, fm_s = self._fonts()
            return (pad + self._thumb_h() + GAP + fm_s.height() + pad
                    + CARD_MY * 2)
        return TEXT_ROW_H

    @staticmethod
    def _quantize(h: int, unit: int) -> int:
        """把行高凑成文本行高的整数倍。

        列表靠「可视高度 = 行高整数倍」来消除上下半截行；只要有一行不是
        整数倍，滚到它那儿又会露半截。图片行比文本行高，向上取整到
        整数倍即可（多出来的几像素就是留白）。
        """
        if unit <= 0:
            return h
        n = max(1, -(-h // unit))
        return n * unit

    def text_row_height(self) -> int:
        """普通文本行的高度，给列表对齐「可视高度=行高整数倍」用。"""
        pad = int(self.cfg["row_padding"])
        if self.cfg["compact_mode"]:
            return max(TEXT_ROW_COMPACT_H, pad * 2 + 22)
        return TEXT_ROW_H

    def sizeHint(self, option, index) -> QSize:
        item = index.data(ROLE_ITEM)
        # 宽度必须给 0，让视图自己按视口宽排版。
        # 返回 option.rect.width() 会出事：纵向滚动条一出现，视口窄 12px，
        # 但缓存下来的行宽还是旧值，于是内容比视口宽 → 冒出横向滚动条
        # → 它又吃掉底部一行的高度，最后一条被截成半个字
        return QSize(0, self._row_height(item))

    # ------------------------------------------------------------ 缩略图
    def _load_thumb(self, item: Item, target_h: int) -> QPixmap | None:
        if not item.thumb_path:
            return None
        key = f"{item.thumb_path}|{target_h}"
        hit = self._pix.get(key)
        if hit is not None:
            return hit
        path = abs_path(item.thumb_path)
        if not path.exists():
            return None
        pm = QPixmap(str(path))
        if pm.isNull():
            return None
        pm = pm.scaledToHeight(target_h, Qt.SmoothTransformation)
        self._pix[key] = pm
        self._pix_order.append(key)
        while len(self._pix_order) > self._max_pix:
            old = self._pix_order.pop(0)
            self._pix.pop(old, None)
        return pm

    def clear_cache(self) -> None:
        self._pix.clear()
        self._pix_order.clear()

    # ------------------------------------------------------------ 绘制
    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        item: Item | None = index.data(ROLE_ITEM)
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)

        rect = option.rect
        selected = bool(option.state & QStyle.State_Selected)
        hovered = bool(option.state & QStyle.State_MouseOver)

        # 卡片样式：先在整行铺底色，再缩进 CARD_MX/CARD_MY 画圆角卡片
        painter.fillRect(rect, CARD_GAP_BG)
        if item is None:
            painter.restore()
            return
        card = rect.adjusted(CARD_MX, CARD_MY, -CARD_MX, -CARD_MY)
        if card.width() <= 4 or card.height() <= 4:
            painter.restore()
            return

        seq_colored = self._seq_colored(item)
        seq_prog = bool(item is not None and item.id
                        and int(item.id) in self.seq_progress_ids)
        seq_anchor = bool(item is not None and item.id and not seq_prog
                          and self.seq_anchor_color is not None
                          and int(item.id) == int(self.seq_anchor_id))
        # 只标「刚取用的那些」，不是所有用过的都标
        copied = (bool(self.cfg["highlight_pasted"])
                  and (item.db_file, item.id) in self.copied_keys)
        # 连续粘贴颜色优先（跟小窗口一致）：进度 #FF9966 > 锚点绿/紫 > 选中蓝
        border: QColor | None
        border_w = 1
        if seq_prog:
            bg = QColor("#FF9966")
            border = None
        elif seq_anchor:
            bg = self.seq_anchor_color
            border = None
        elif selected:
            bg = SEL_BG
            border = QColor("#005FB8")
        elif item is not None and item.macro_generated:
            bg = MACRO_BG
            border = None
        elif hovered:
            bg = QColor("#F3F8FF")
            border = QColor("#A9C7E8")
        else:
            bg = QColor("#FFFFFF")
            border = QColor("#D9E0E8")
        if copied:
            # 刚取用的条目：卡片整圈红色描边（不再左侧加红条，免得压住序号）
            border = COPIED_COLOR
            border_w = 2
        inset = border_w / 2.0
        painter.setPen(QPen(border, border_w) if border is not None else Qt.NoPen)
        painter.setBrush(bg)
        painter.drawRoundedRect(QRectF(card).adjusted(inset, inset, -inset, -inset),
                                CARD_R, CARD_R)
        painter.setBrush(Qt.NoBrush)

        rect = card

        pad = int(self.cfg["row_padding"])
        title_font, sub_font, fm_t, fm_s = self._fonts()

        color = QColor("#1A1A1A")
        if seq_colored:
            color = QColor("#1A1A1A")        # 连续粘贴色底上用深色字
        elif copied and item.macro_generated:
            # 橙底上红字看不清：宏生成的条目取用后改用极浅青白
            color = MACRO_COPIED_COLOR
        elif copied:
            color = QColor(self.cfg["highlight_color"] or COPIED_COLOR)
        if selected and not seq_colored:
            # 选中时整行反白，红字在蓝底上看不清，让位给白色；
            # 但为了还能认出「这条就是刚复制的」，卡片红描边还在
            color = SEL_FG
        # 富文本（is_html）改用紫色标题标记：图标换成来源程序图标后，
        # 靠这个颜色一眼能看出这条是带格式的富文本
        if (item.kind == KIND_TEXT and item.is_html
                and not seq_colored and not copied and not selected
                and not item.macro_generated):
            color = QColor("#9457EB")


        slot = item.slot

        if self._is_image_row(item):
            self._paint_image_row(painter, rect, item, pad, title_font,
                                  sub_font, fm_t, fm_s, color, slot, selected,
                                  copied)
        else:
            self._paint_text_row(painter, rect, item, pad, title_font,
                                 sub_font, fm_t, fm_s, color, slot, selected)

        # 星标
        if item.starred:
            painter.setFont(QFont("Segoe UI Symbol", 11))
            painter.setPen(STAR_COLOR)
            painter.drawText(
                QRect(rect.right() - 20, rect.top() + pad, 16, 16),
                Qt.AlignCenter, "★",
            )
        painter.restore()

    # ------------------------------------------------------------ 序号标签
    def _draw_slot(self, painter: QPainter, x: int, y: int, h: int, ch: str,
                   font: QFont, selected: bool = False) -> int:
        """画行首行号（纯数字，右对齐，蓝色）。返回右边界。

        不加白底方块：选中时也直接画在卡片底色上，保持干净。
        宽度按这一行数字自己的位数走：1 位数窄、「7043」这种 4 位数宽。
        """
        digits = max(1, len(ch))
        width = max(SLOT_W, QFontMetrics(font).horizontalAdvance("0") * digits + 8)
        painter.setFont(font)
        # 深蓝选中底上蓝字看不清，改用白色；依然不加白底方块
        painter.setPen(QColor("#FFFFFF") if selected else SLOT_COLOR)
        painter.drawText(QRect(x, y, width - 2, h),
                         Qt.AlignRight | Qt.AlignVCenter, ch)
        return x + width

    # ------------------------------------------------------------ 树形标记
    def _draw_tree_marks(self, painter: QPainter, x: int, rect: QRect, item: Item,
                         selected: bool = False) -> int:
        """画树形连接线和折叠箭头，返回内容起始 x。

        竖线必须一行接一行地从行顶画到行底，只在最后一个子项那里拐个弯。
        每行只画半截的话，行与行之间就断开了，看着是一截一截的碎线。
        """
        line = SEL_SUB if selected else QColor("#C0C0C0")
        base = x
        if item.depth:
            painter.setPen(QPen(line, 1))
            # 祖先层：后面还有兄弟就一直画到底，否则这一层不画
            for lvl, has_next in enumerate(item.tree_lines):
                if has_next:
                    lx = base + lvl * TREE_INDENT + 5
                    painter.drawLine(lx, rect.top(), lx, rect.bottom())
            # 自己这一层：最后一个画 └，其余的竖线穿到底（├）
            lx = base + (item.depth - 1) * TREE_INDENT + 5
            mid = rect.top() + rect.height() // 2
            painter.drawLine(lx, rect.top(), lx,
                             mid if item.is_last else rect.bottom())
            painter.drawLine(lx, mid, lx + 7, mid)
            x = base + item.depth * TREE_INDENT + 7
        if item.has_children:
            # 旧版是资源管理器那种方框 +/-，不是三角：
            # 折叠 [+]、展开 [-]
            bs = 11
            by = rect.top() + (rect.height() - bs) // 2
            box = QRect(x, by, bs, bs)
            painter.setPen(QPen(SEL_FG if selected else QColor("#7A7A7A"), 1))
            painter.setBrush(QColor(255, 255, 255, 50) if selected else QColor("#FFFFFF"))
            painter.drawRect(box)
            cy = box.center().y()
            painter.drawLine(box.left() + 3, cy, box.right() - 3, cy)
            if item.collapsed:
                cx = box.center().x()
                painter.drawLine(cx, box.top() + 3, cx, box.bottom() - 3)
            painter.setBrush(Qt.NoBrush)
            x += bs + 4
        return x

    # ------------------------------------------------------- 图片行（垂直）
    def _paint_image_row(self, painter, rect, item, pad, title_font,
                         sub_font, fm_t, fm_s, color, slot: str = "",
                         selected: bool = False, copied: bool = False) -> None:
        seq_colored = self._seq_colored(item)
        x = rect.left() + pad
        avail = rect.width() - pad * 2 - (16 if item.starred else 0)

        if self.cfg["compact_mode"]:
            # 精简模式：只有序号和缩略图，分辨率/来源/时间都不显示
            if slot:
                x = self._draw_slot(painter, x, rect.top(), rect.height(), slot,
                                    title_font, selected) + SLOT_GAP
            x = self._draw_tree_marks(painter, x, rect, item, selected)
            pm = self._load_thumb(item, self._thumb_h())
            if pm is not None:
                max_w = rect.right() - pad - x
                if pm.width() > max_w:
                    pm = pm.scaledToWidth(max_w, Qt.SmoothTransformation)
                box = QRect(x, rect.top() + (rect.height() - pm.height()) // 2,
                            pm.width(), pm.height())
                painter.fillRect(box, QColor("#FAFAFA"))
                painter.drawPixmap(box, pm)
                painter.setPen(QPen(QColor("#D8D8D8"), 1))
                painter.drawRect(box)
            return

        y = rect.top() + pad

        # 序号贴着缩略图左侧，垂直居中
        if slot:
            x0 = x
            x = self._draw_slot(painter, x, y, self._thumb_h(), slot, title_font,
                                selected) + SLOT_GAP
            avail -= x - x0
        x2 = self._draw_tree_marks(painter, x, rect, item, selected)
        avail -= x2 - x
        x = x2

        # 1) 缩略图（宽度不超过列表可用宽度：要扣掉左侧行号/树形占掉的宽度）
        pm = self._load_thumb(item, self._thumb_h())
        if pm is not None:
            max_w = rect.right() - pad - x
            if max_w > 0 and pm.width() > max_w:
                pm = pm.scaledToWidth(max_w, Qt.SmoothTransformation)
            box = QRect(x, y, pm.width(), pm.height())
            painter.fillRect(box, QColor("#FAFAFA"))
            painter.drawPixmap(box, pm)
            painter.setPen(QPen(QColor("#D8D8D8"), 1))
            painter.drawRect(box)
            y += pm.height() + GAP

        # 2) 来源 + 分辨率 + 时间
        #    图片行没有标题文字，要标「刚取用」就标这一行
        painter.setFont(sub_font)
        if seq_colored:
            painter.setPen(QColor("#3A1A00"))
        elif copied:
            painter.setPen(color)
        elif selected:
            painter.setPen(SEL_SUB)
        elif item.macro_generated:
            painter.setPen(QColor("#3A1A00"))      # 橙底上用深棕副标题才看得清
        else:
            painter.setPen(QColor("#8A8A8A"))
        sub = fm_s.elidedText(item.subtitle_meta(), Qt.ElideRight, avail)
        painter.drawText(
            QRect(x, y, avail, fm_s.height()),
            Qt.AlignLeft | Qt.AlignVCenter, sub,
        )

    # ------------------------------------------------------- 文本/文件行
    def _paint_text_row(self, painter, rect, item, pad, title_font,
                        sub_font, fm_t, fm_s, color, slot: str = "",
                        selected: bool = False) -> None:
        seq_colored = self._seq_colored(item)
        copied = (bool(self.cfg["highlight_pasted"])
                  and (item.db_file, item.id) in self.copied_keys)
        x = rect.left() + pad
        if slot:
            x = self._draw_slot(painter, x, rect.top(), rect.height(), slot,
                                title_font, selected) + SLOT_GAP
        x = self._draw_tree_marks(painter, x, rect, item, selected)

        title = item.title or (item.content.splitlines()[0] if item.content else "")
        if not title:
            title = f"({item.kind_label})"

        if self.cfg["compact_mode"]:
            # 精简模式：不画类型图标、不画「来自 xxx · 时间」那行
            avail = max(20, rect.right() - pad - (16 if item.starred else 0) - x)
            if item.kind == KIND_FOLDER or item.has_children:
                # 文件夹在精简模式也得有图标：光一个 ▼ 太弱，
                # 看不出这是「能往里塞东西」的容器
                fs = 14
                fy = rect.top() + (rect.height() - fs) // 2
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor("#FFFFFF") if selected else QColor("#F7D774"))
                painter.drawRoundedRect(QRect(x, fy + 3, fs, fs - 3), 2, 2)
                painter.drawRoundedRect(QRect(x, fy, max(6, fs // 2), 5), 1, 1)
                painter.setBrush(Qt.NoBrush)
                x += fs + 4
                avail -= fs + 4
            elif item.kind == KIND_FILES:
                # 文件列表：小号黄纸文件图标
                fw, fh = 12, 14
                fy = rect.top() + (rect.height() - fh) // 2
                paper = QRect(x, fy, fw, fh)
                painter.setPen(QPen(QColor("#FFFFFF") if selected else QColor("#D9A521"), 1))
                painter.setBrush(QColor(255, 255, 255, 200) if selected else QColor("#FFE9A8"))
                painter.drawRoundedRect(paper, 1, 1)
                painter.setPen(QPen(QColor("#FFFFFF") if selected else QColor("#C89B2A"), 1))
                for i in range(2):
                    ly = paper.top() + 5 + i * 4
                    painter.drawLine(paper.left() + 2, ly, paper.right() - 3, ly)
                painter.setBrush(Qt.NoBrush)
                x += fw + 5
                avail -= fw + 5
            elif item.kind == KIND_TEXT and color_of_text(item.content) is not None:
                # 颜色代码：标题前画一个小色块
                col = color_of_text(item.content)
                sz = 16
                sq = QRect(x, rect.top() + (rect.height() - sz) // 2, sz, sz)
                painter.setPen(QPen(QColor("#FFFFFF") if selected else QColor("#C9D0D8"), 1))
                painter.setBrush(col)
                painter.drawRoundedRect(sq, 3, 3)
                painter.setBrush(Qt.NoBrush)
                x += sz + 6
                avail -= sz + 6
            elif item.is_html:
                # 富文本例外：粘出去是带格式的，跟纯文本结果不一样，
                # 别的东西都省了，这个标记得留着
                badge = QRect(x, rect.top() + (rect.height() - 12) // 2, 22, 12)
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor("#FFFFFF") if selected else QColor("#2B579A"))
                painter.drawRoundedRect(badge, 2, 2)
                painter.setPen(QColor("#2B579A") if selected else QColor("#FFFFFF"))
                painter.setFont(QFont("Segoe UI", 5, QFont.Bold))
                painter.drawText(badge, Qt.AlignCenter, "HTML")
                painter.setBrush(Qt.NoBrush)
                x += 26
                avail -= 26
            painter.setFont(title_font)
            painter.setPen(color)
            painter.drawText(
                QRect(x, rect.top(), avail, rect.height()),
                Qt.AlignLeft | Qt.AlignVCenter,
                fm_t.elidedText(title.replace("\n", " "), Qt.ElideRight, avail),
            )
            return

        content_x = self._draw_kind_icon(painter, x, rect, item, selected) + 8
        text_right = rect.right() - pad - (16 if item.starred else 0)
        avail = max(20, text_right - content_x)

        two_line = rect.height() >= 42
        block_h = fm_t.height() + (fm_s.height() + 2 if two_line else 0)
        y = rect.top() + (rect.height() - block_h) // 2

        painter.setFont(title_font)
        painter.setPen(color)
        painter.drawText(
            QRect(content_x, y, avail, fm_t.height()),
            Qt.AlignLeft | Qt.AlignVCenter,
            fm_t.elidedText(title.replace("\n", " "), Qt.ElideRight, avail),
        )
        y += fm_t.height()

        if two_line:
            painter.setFont(sub_font)
            if seq_colored:
                painter.setPen(QColor("#3A1A00"))
            elif copied:
                painter.setPen(color)
            elif selected:
                painter.setPen(SEL_SUB)
            elif item.macro_generated:
                painter.setPen(QColor("#3A1A00"))      # 橙底上用深棕副标题才看得清
            else:
                painter.setPen(QColor("#8A8A8A"))
            sub_txt = item.subtitle()
            if item.kind == KIND_TEXT and color_of_text(item.content) is not None:
                sub_txt = "颜色 · " + sub_txt
            painter.drawText(
                QRect(content_x, y + 2, avail, fm_s.height()),
                Qt.AlignLeft | Qt.AlignVCenter,
                fm_s.elidedText(sub_txt, Qt.ElideRight, avail),
            )

    def _draw_kind_icon(self, painter: QPainter, x: int, rect: QRect, item: Item,
                        selected: bool = False) -> int:
        """按内容类型画图标：文件夹 / 富文本 / 链接 / 图片 / 文件 / 纯文本。

        全部手绘，不用 emoji —— 中文字体缺 emoji 时会显示成方块。
        """
        size = 26
        # 图标中心对齐到文字块中心：非精简模式是「标题+副标题」两行整体，
        # 不是整行居中，否则会比文字低半截
        if not self.cfg["compact_mode"] and rect.height() >= 42:
            _, _, fm_t, fm_s = self._fonts()
            block_h = fm_t.height() + fm_s.height() + 2
            block_top = rect.top() + (rect.height() - block_h) // 2
            cy = block_top + block_h // 2
        else:
            cy = rect.center().y()
        y = cy - size // 2
        box = QRect(x, y, size, size)

        # 1) 文件夹：有子项的都算（用户常拿一条普通文本当容器）
        if item.kind == KIND_FOLDER or item.has_children:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#E8F1FF") if selected else QColor("#F7D774"))
            body = QRect(x, y + 5, size, size - 5)
            painter.drawRoundedRect(body, 3, 3)
            painter.drawRoundedRect(QRect(x, y, max(10, int(size * 0.5)), 8), 2, 2)
            painter.setBrush(Qt.NoBrush)
            return body.right()

        # 1.5) 颜色代码：直接画出这个颜色的色块（白/浅色块加细边框）
        if item.kind == KIND_TEXT:
            col = color_of_text(item.content)
            if col is not None:
                sq = box.adjusted(2, 2, -2, -2)
                painter.setPen(QPen(QColor("#FFFFFF") if selected else QColor("#C9D0D8"), 1))
                painter.setBrush(col)
                painter.drawRoundedRect(sq, 4, 4)
                painter.setBrush(Qt.NoBrush)
                return box.right()

        # 1.8) 来源程序图标：有就优先用（比如 turbo / WorkBuddy 的图标）
        if item.kind in (KIND_TEXT, KIND_FILES):
            pm = self._app_icon(item.src_app)
            if pm is not None:
                # 高 DPI 下图标 pixmap 是物理像素，drawPixmap 按逻辑尺寸画；
                # 用物理宽高算居中会被放大倍数带偏（图标看着偏上），
                # 这里换算成逻辑尺寸再居中
                dpr = pm.devicePixelRatio() or 1.0
                lw = pm.width() / dpr
                lh = pm.height() / dpr
                painter.drawPixmap(int(round(x + (size - lw) / 2)),
                                   int(round(y + (size - lh) / 2)), pm)
                return box.right()

        # 2) 富文本：蓝底白字 HTML
        if item.kind == KIND_TEXT and item.is_html:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#FFFFFF") if selected else QColor("#2B579A"))
            painter.drawRoundedRect(box, 3, 3)
            painter.setPen(QColor("#2B579A") if selected else QColor("#FFFFFF"))
            painter.setFont(QFont("Segoe UI", 6, QFont.Bold))
            painter.drawText(box, Qt.AlignCenter, "HTML")
            painter.setBrush(Qt.NoBrush)
            return box.right()

        # 3) 链接：蓝底白箭头
        if item.kind == KIND_TEXT and item.is_link:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#FFFFFF") if selected else QColor("#0B6BCB"))
            painter.drawRoundedRect(box, 3, 3)
            painter.setPen(QColor("#0B6BCB") if selected else QColor("#FFFFFF"))
            painter.setFont(QFont("Segoe UI", 12, QFont.Bold))
            painter.drawText(box, Qt.AlignCenter, "\u2197")
            painter.setBrush(Qt.NoBrush)
            return box.right()

        # 4) 图片：浅蓝相框 + 一个小太阳
        if item.kind == KIND_IMAGE:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(255, 255, 255, 60) if selected else QColor("#EAF3FF"))
            painter.drawRoundedRect(box, 3, 3)
            painter.setPen(QPen(QColor("#FFFFFF") if selected else QColor("#3B7DD8"), 1))
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(box.adjusted(4, 6, -4, -6))
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor("#FFFFFF") if selected else QColor("#3B7DD8"))
            painter.drawEllipse(box.adjusted(7, 9, -14, -14))
            painter.setBrush(Qt.NoBrush)
            return box.right()

        # 5) 文件列表：黄纸 + 折角 + 横线（旧版这种彩色文件图标）
        if item.kind == KIND_FILES:
            paper = QRect(x + 3, y + 1, size - 6, size - 2)
            painter.setPen(QPen(QColor("#FFFFFF") if selected else QColor("#D9A521"), 1))
            painter.setBrush(QColor(255, 255, 255, 200) if selected else QColor("#FFE9A8"))
            painter.drawRoundedRect(paper, 2, 2)
            # 右上折角
            painter.drawLine(paper.right() - 7, paper.top(),
                             paper.right() - 7, paper.top() + 7)
            painter.drawLine(paper.right() - 7, paper.top() + 7,
                             paper.right(), paper.top() + 7)
            # 三条横线
            painter.setPen(QPen(QColor("#FFFFFF") if selected else QColor("#C89B2A"), 1))
            for i in range(3):
                ly = paper.top() + 11 + i * 4
                painter.drawLine(paper.left() + 3, ly, paper.right() - 9, ly)
            painter.setBrush(Qt.NoBrush)
            return paper.right()

        # 6) 纯文本：白纸 + 三条横线
        paper = QRect(x + 3, y + 1, size - 6, size - 2)
        painter.setPen(QPen(QColor("#FFFFFF") if selected else QColor("#A8B2BD"), 1))
        painter.setBrush(QColor(255, 255, 255, 230) if selected else QColor("#FFFFFF"))
        painter.drawRoundedRect(paper, 2, 2)
        painter.setPen(QPen(QColor("#FFFFFF") if selected else QColor("#B8C2CC"), 1))
        for i in range(3):
            ly = paper.top() + 7 + i * 5
            painter.drawLine(paper.left() + 4, ly, paper.right() - 4, ly)
        painter.setBrush(Qt.NoBrush)
        return paper.right()
