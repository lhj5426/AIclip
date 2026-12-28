"""独立的大图查看窗口（参考 KwikPaste 的 viewer）。

从悬浮窗点图片或按 F8 打开，支持：
- 滚轮以鼠标为中心缩放、适应窗口、原始大小
- 拖拽平移、向右旋转
- 上一张 / 下一张（在当前列表里的图片条目之间切换）
- 复制图片、另存为、用系统默认应用打开
- 双击在「适应窗口 / 原始大小」之间切换，Esc / 右键关闭
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, Qt, QUrl
from PySide6.QtGui import (
    QColor, QDesktopServices, QFont, QGuiApplication, QImage, QImageReader,
    QPainter, QPixmap, QTransform,
)
from PySide6.QtWidgets import (
    QFileDialog, QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget,
)

from ..db import KIND_IMAGE, Item
from ..storage import abs_path

MIN_ZOOM = 0.05
MAX_ZOOM = 8.0

_QSS = (
    "QWidget#viewerRoot{background:#1E1E1E;}"
    "QFrame#viewerBar{background:#252526;border-bottom:1px solid #333333;}"
    "QLabel#viewerInfo{color:#C8C8C8;font-size:9pt;background:transparent;}"
    "QPushButton{border:1px solid #3C3C3C;background:#2D2D2D;color:#E6E6E6;"
    "border-radius:4px;padding:4px 10px;font-size:9pt;}"
    "QPushButton:hover{background:#3A3A3A;border-color:#5A5A5A;}"
    "QPushButton:pressed{background:#454545;}"
    "QPushButton:disabled{color:#6A6A6A;border-color:#333333;}"
)


class _ImageStage(QWidget):
    """画布：按当前缩放/旋转/平移画出图片，处理滚轮缩放和拖拽平移。"""

    def __init__(self, viewer: "ImageViewerWindow"):
        super().__init__(viewer)
        self.viewer = viewer
        self.setMouseTracking(True)
        self.setCursor(Qt.OpenHandCursor)
        self._pan = QPointF(0, 0)
        self._drag_from: QPoint | None = None

    def set_pan(self, p: QPointF) -> None:
        self._pan = p
        self.update()

    def pan(self) -> QPointF:
        return self._pan

    def reset_pan(self) -> None:
        self._pan = QPointF(0, 0)
        self.update()

    def paintEvent(self, e) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#1E1E1E"))
        img = self.viewer.rotated_image()
        if img is None or img.isNull():
            p.setPen(QColor("#8A8A8A"))
            p.drawText(self.rect(), Qt.AlignCenter, "图片无法显示或文件不存在")
            return
        z = self.viewer.zoom()
        w = img.width() * z
        h = img.height() * z
        # 图片中心对齐画布中心 + 平移
        x = (self.width() - w) / 2 + self._pan.x()
        y = (self.height() - h) / 2 + self._pan.y()
        p.setRenderHint(QPainter.SmoothPixmapTransform, z < 3)
        p.drawImage(QRectF(x, y, w, h), img)

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self.viewer._stage_resized()

    def wheelEvent(self, e) -> None:
        delta = e.angleDelta().y()
        if delta == 0:
            return
        factor = 1.15 if delta > 0 else 1 / 1.15
        self.viewer.zoom_at(factor, e.position())
        e.accept()

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.LeftButton:
            self._drag_from = e.globalPosition().toPoint()
            self.setCursor(Qt.ClosedHandCursor)
            e.accept()
        elif e.button() == Qt.RightButton:
            self.window().close()
            e.accept()

    def mouseMoveEvent(self, e) -> None:
        if self._drag_from is not None:
            now = e.globalPosition().toPoint()
            d = now - self._drag_from
            self._drag_from = now
            p = self.viewer.stage.pan()
            self.viewer.set_pan(QPointF(p.x() + d.x(), p.y() + d.y()))
            e.accept()
        # 鼠标停在图片上时显示上下箭头切换光标？先保持简单：可拖就手形
        elif self.viewer.can_pan():
            self.setCursor(Qt.OpenHandCursor)

    def mouseReleaseEvent(self, e) -> None:
        if e.button() == Qt.LeftButton:
            self._drag_from = None
            self.setCursor(Qt.OpenHandCursor)
            e.accept()

    def mouseDoubleClickEvent(self, e) -> None:
        if e.button() == Qt.LeftButton:
            # 双击在「适应窗口」和「原始大小」之间切
            self.viewer.toggle_fit_actual()
            e.accept()


class ImageViewerWindow(QWidget):
    """独立大图查看窗口。"""

    def __init__(self, cfg=None, parent=None):
        super().__init__(None)
        self.cfg = cfg
        self.setWindowTitle("图片预览")
        self.setWindowFlags(Qt.Window)
        self.setMinimumSize(480, 360)
        self.setStyleSheet(_QSS)
        self.setFocusPolicy(Qt.StrongFocus)

        self._items: list[Item] = []
        self._index = -1
        self._image: QImage | None = None
        self._rotated: QImage | None = None
        self._rotation = 0         # 0 / 90 / 180 / 270
        self._zoom = 1.0
        self._fitted = True        # 是否处于「适应窗口」状态

        root = QWidget(self)
        root.setObjectName("viewerRoot")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(root)

        lay = QVBoxLayout(root)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        # ---- 顶部工具条
        bar = QFrame()
        bar.setObjectName("viewerBar")
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(8, 5, 8, 5)
        bl.setSpacing(5)
        self.info = QLabel("")
        self.info.setObjectName("viewerInfo")
        bl.addWidget(self.info, 1)

        def mk(text: str, tip: str, slot) -> QPushButton:
            b = QPushButton(text)
            b.setToolTip(tip)
            b.setFocusPolicy(Qt.NoFocus)
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(slot)
            bl.addWidget(b)
            return b

        self.btn_prev = mk("上一张", "上一张图片（←）", self.prev_image)
        self.btn_next = mk("下一张", "下一张图片（→）", self.next_image)
        self.btn_zoom_out = mk("缩小", "缩小（- / 滚轮）", lambda: self.zoom_by(1 / 1.2))
        self.btn_zoom_in = mk("放大", "放大（+ / 滚轮）", lambda: self.zoom_by(1.2))
        self.btn_fit = mk("适应窗口", "适应窗口（0 / 双击图片）", self.fit_to_window)
        self.btn_actual = mk("原始大小", "100% 显示（1）", self.actual_size)
        self.btn_rot = mk("向右旋转", "顺时针旋转 90°（R）", self.rotate_right)
        self.btn_copy = mk("复制", "复制图片到剪贴板（Ctrl+C）", self.copy_image)
        self.btn_save = mk("另存为", "另存为文件（Ctrl+S）", self.save_as)
        self.btn_open = mk("用默认应用打开", "用系统默认程序打开原图", self.open_external)
        lay.addWidget(bar)

        # ---- 图片区
        self.stage = _ImageStage(self)
        lay.addWidget(self.stage, 1)

    # ------------------------------------------------------------ 数据
    def set_items(self, items: list[Item], item: Item) -> None:
        self._items = [it for it in (items or []) if it is not None and it.kind == KIND_IMAGE]
        idx = -1
        for i, it in enumerate(self._items):
            if it.id and item.id and it.id == item.id:
                idx = i
                break
        if idx < 0:
            self._items.append(item)
            idx = len(self._items) - 1
        self._index = idx
        self._load_current()

    def show_item(self, item: Item, items: list[Item] | None = None) -> None:
        if not getattr(self, "_sized_once", False):
            self._sized_once = True
            scr = QGuiApplication.primaryScreen()
            if scr is not None:
                g = scr.availableGeometry()
                self.resize(max(480, min(1180, int(g.width() * 0.78))),
                            max(360, min(820, int(g.height() * 0.82))))
        self.set_items(items if items is not None else [item], item)
        self.show()
        self.raise_()
        self.activateWindow()
        self.setFocus()

    def _load_current(self) -> None:
        if not (0 <= self._index < len(self._items)):
            return
        item = self._items[self._index]
        self._rotation = 0
        self._rotated = None
        self._zoom = 1.0
        self._fitted = True
        self.stage.reset_pan()
        img = QImage()
        if item.img_path:
            path = abs_path(item.img_path)
            if path.exists():
                reader = QImageReader(str(path))
                reader.setAutoTransform(True)
                img = reader.read()
        self._image = img if not img.isNull() else None
        self._cur_item = item
        self._update_buttons()
        self._fit_now()
        self._update_info()

    def _update_buttons(self) -> None:
        has = self._image is not None
        multi = len(self._items) > 1
        self.btn_prev.setEnabled(multi)
        self.btn_next.setEnabled(multi)
        for b in (self.btn_zoom_out, self.btn_zoom_in, self.btn_fit,
                  self.btn_actual, self.btn_rot, self.btn_copy,
                  self.btn_save):
            b.setEnabled(has)
        try:
            p = abs_path(self._cur_item.img_path) if self._cur_item else None
            self.btn_open.setEnabled(bool(p and p.exists()))
        except Exception:
            self.btn_open.setEnabled(False)

    def _update_info(self) -> None:
        parts = []
        if len(self._items) > 1 and self._index >= 0:
            parts.append(f"{self._index + 1} / {len(self._items)}")
        if self._image is not None:
            r = self.rotated_image()
            parts.append(f"{r.width()}×{r.height()}")
            parts.append(f"{int(round(self._zoom * 100))}%")
        self.info.setText(" · ".join(parts) if parts else "没有图片")

    # ------------------------------------------------------------ 显示状态
    def rotated_image(self) -> QImage | None:
        if self._image is None:
            return None
        if self._rotation % 360 == 0:
            return self._image
        if self._rotated is None:
            self._rotated = self._image.transformed(
                QTransform().rotate(self._rotation), Qt.SmoothTransformation)
        return self._rotated

    def zoom(self) -> float:
        return self._zoom

    def can_pan(self) -> bool:
        img = self.rotated_image()
        if img is None:
            return False
        return (img.width() * self._zoom > self.stage.width()
                or img.height() * self._zoom > self.stage.height())

    def set_pan(self, p: QPointF) -> None:
        self.stage.set_pan(p)

    def _fit_zoom(self) -> float:
        img = self.rotated_image()
        if img is None:
            return 1.0
        sw, sh = max(1, self.stage.width()), max(1, self.stage.height())
        # 大图缩小到能看全，小图不放大（跟 KwikPaste 一样）
        return min(1.0, sw / img.width(), sh / img.height())

    def _fit_now(self) -> None:
        if self._image is None:
            self.stage.update()
            return
        self._zoom = self._fit_zoom()
        self._fitted = True
        self.stage.update()
        self._update_info()

    def fit_to_window(self) -> None:
        self._fit_now()

    def actual_size(self) -> None:
        if self._image is None:
            return
        self._zoom = 1.0
        self._fitted = False
        self.stage.reset_pan()
        self.stage.update()
        self._update_info()

    def toggle_fit_actual(self) -> None:
        if self._fitted:
            self.actual_size()
        else:
            self.fit_to_window()

    def zoom_by(self, factor: float) -> None:
        if self._image is None:
            return
        center = QPointF(self.stage.width() / 2, self.stage.height() / 2)
        self.zoom_at(factor, center)

    def zoom_at(self, factor: float, pos: QPointF) -> None:
        """以鼠标位置为锚点缩放：鼠标下的那个像素保持不动。"""
        if self._image is None:
            return
        old = self._zoom
        new = max(MIN_ZOOM, min(MAX_ZOOM, old * factor))
        if abs(new - old) < 1e-6:
            return
        img = self.rotated_image()
        sw, sh = self.stage.width(), self.stage.height()
        # pos 相对画布中心，加上平移反推图片中心坐标
        px = pos.x() - sw / 2 - self.stage.pan().x()
        py = pos.y() - sh / 2 - self.stage.pan().y()
        # 锚点在图片上的位置（以缩放后的像素计）
        ax = px / old
        ay = py / old
        new_px = ax * new
        new_py = ay * new
        # 新平移：让锚点仍落在原屏幕位置
        pan_x = pos.x() - sw / 2 - new_px
        pan_y = pos.y() - sh / 2 - new_py
        self._zoom = new
        self._fitted = False
        self.stage.set_pan(QPointF(pan_x, pan_y))
        self.stage.update()
        self._update_info()

    def rotate_right(self) -> None:
        if self._image is None:
            return
        self._rotation = (self._rotation + 90) % 360
        self._rotated = None
        if self._fitted:
            self._zoom = self._fit_zoom()
        self.stage.reset_pan()
        self.stage.update()
        self._update_info()

    def _stage_resized(self) -> None:
        """画布大小变了（窗口刚显示/布局完成/拉动窗口）：适应状态下重算缩放。

        只在主窗 resizeEvent 里算不行：那时子布局还没跑完，stage 还是旧尺寸，
        算出来会是很小的比例（图片显示成小小一块）。
        """
        if self._fitted and self._image is not None:
            self._zoom = self._fit_zoom()
            self._update_info()
            self.stage.update()

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self._stage_resized()

    # ------------------------------------------------------------ 切换图片
    def prev_image(self) -> None:
        if len(self._items) <= 1:
            return
        self._index = (self._index - 1) % len(self._items)
        self._load_current()

    def next_image(self) -> None:
        if len(self._items) <= 1:
            return
        self._index = (self._index + 1) % len(self._items)
        self._load_current()

    # ------------------------------------------------------------ 操作
    def copy_image(self) -> None:
        img = self.rotated_image()
        if img is None:
            return
        QGuiApplication.clipboard().setImage(img)
        self._flash("已复制图片")

    def save_as(self) -> None:
        img = self.rotated_image()
        if img is None or self._cur_item is None:
            return
        import time
        stamp = time.strftime("%Y%m%d_%H%M%S")
        base = f"图片_{stamp}.png"
        path, _ = QFileDialog.getSaveFileName(
            self, "图片另存为", base,
            "PNG 图片 (*.png);;JPEG 图片 (*.jpg *.jpeg);;BMP 图片 (*.bmp)")
        if not path:
            return
        ok = False
        if path.lower().endswith((".jpg", ".jpeg")):
            ok = img.save(path, "JPEG", 95)
        else:
            ok = img.save(path)
        self._flash("已保存" if ok else "保存失败")

    def open_external(self) -> None:
        if self._cur_item is None or not self._cur_item.img_path:
            return
        p = abs_path(self._cur_item.img_path)
        if not p.exists():
            self._flash("原图文件不存在")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(p)))

    def _flash(self, text: str) -> None:
        """把提示临时显示在信息栏里，1.5 秒后恢复。"""
        from PySide6.QtCore import QTimer
        self.info.setText(text)
        QTimer.singleShot(1500, self._update_info)

    # ------------------------------------------------------------ 键盘
    def keyPressEvent(self, e) -> None:
        k = e.key()
        mods = e.modifiers()
        if k == Qt.Key_Escape:
            self.close()
        elif k in (Qt.Key_Plus, Qt.Key_Equal):
            self.zoom_by(1.2)
        elif k == Qt.Key_Minus:
            self.zoom_by(1 / 1.2)
        elif k == Qt.Key_0:
            self.fit_to_window()
        elif k == Qt.Key_1:
            self.actual_size()
        elif k == Qt.Key_R:
            self.rotate_right()
        elif k == Qt.Key_Left:
            self.prev_image()
        elif k == Qt.Key_Right:
            self.next_image()
        elif (mods & Qt.ControlModifier) and k == Qt.Key_C:
            self.copy_image()
        elif (mods & Qt.ControlModifier) and k == Qt.Key_S:
            self.save_as()
        else:
            super().keyPressEvent(e)

    def closeEvent(self, e) -> None:
        super().closeEvent(e)

    def hideEvent(self, e) -> None:
        super().hideEvent(e)
        # 大图很占内存：关窗就把解码结果放掉
        self._image = None
        self._rotated = None
        self._items = []
        self._index = -1
