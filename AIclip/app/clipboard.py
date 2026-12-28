"""剪贴板监听：把每次复制变成一条 Item。

用 Qt 的 QClipboard.dataChanged（底层就是 WM_CLIPBOARDUPDATE），
配合 120ms 去抖——很多程序复制时会连续写多个格式（先 DIB 再 UNICODETEXT），
不去抖会一次复制产生两条记录。
"""
from __future__ import annotations

import json
import logging
import time

from PySide6.QtCore import QBuffer, QIODevice, QObject, QTimer, Signal
from PySide6.QtGui import QGuiApplication, QImage, QPixmap

from . import storage, winutil
from .config import CONFIG, Config
from .db import KIND_FILES, KIND_IMAGE, KIND_TEXT, Database, Item

# HTML 里出现这些标签才算真富文本。浏览器复制纯文字时也会带一层
# <html><body> 包装，那种不算——否则所有网页复制的文字都会变 HTML 图标
_RICH_TAGS = (
    # 注意写 "<b>" 不能写 "<b"：后者会把 <body> 也匹配上
    "<b>", "<b ", "<strong", "<i>", "<i ", "<em>", "<em ", "<u>", "<u ",
    "<font", "<table", "<span style", "<span class",
    "<h1", "<h2", "<h3", "<ul", "<ol", "<img", "style=", "class=",
)


_ASCII_BLANK = (" " + chr(9) + chr(13) + chr(10) + chr(11) + chr(12))


def has_content(s: str) -> bool:
    """这段文本算不算「有内容」。

    只把 ASCII 空白（空格/制表/换行）当空白：全角空格 U+3000、不换行空格
    这些是用户在真的复制的排版字符（比如做字幕对齐用的缩进），
    用 str.strip() 判会被整段清空，用户看到的就是「复制了但没记录」。
    """
    return bool(s) and bool(s.strip(_ASCII_BLANK))


def looks_rich(html: str) -> bool:
    if not html:
        return False
    low = html.lower()
    return any(t in low for t in _RICH_TAGS)


class ClipboardWatcher(QObject):
    captured = Signal(int, int)     # (新条目 id, 类型)；id=0 表示没有新条目
    # 图片要在落盘、做缩略图之前先响一声：那些活要花 300ms 左右，
    # 等它们做完再响，听感上就是「截图后过一会儿才响」。
    capture_pending = Signal()
    # (文本, 来源程序, 窗口标题, 窗口句柄, 条目id) 给剪贴板宏触发器用
    text_captured = Signal(str, str, str, int, int)
    skipped = Signal(str)           # 被过滤的原因（调试用）

    def __init__(self, db: Database, cfg: Config = CONFIG, parent=None):
        super().__init__(parent)
        self.db = db
        self.cfg = cfg
        self._cb = QGuiApplication.clipboard()
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._read)
        self._enabled = bool(cfg["monitor_enabled"])
        self._last_hash = ""
        self._last_raw_hash = ""     # 上一张图的原始像素指纹（判重、早响）
        self._last_img_hash = ""     # 上一张图的 JPEG 指纹（入库用）
        self._last_capture_ts = 0.0  # 上一次真正入库的时间（判断「同一次操作」）
        self._last_capture_app = ""  # 上一次入库的来源程序
        # 宏用 set_text 写回剪贴板后的文本指纹：下一次读取时放行「同程序 1.2 秒
        # 去重」，让宏转换出来的内容作为一条新的历史入库
        self._force_hash = ""
        self._force_pending = False   # 空文本时 hash 也是空串，得单独记一笔
        self._last_item_id = 0       # 最近一次捕获对应的历史条目 id
        self._started = False
        # 剪贴板变化那一刻的前台窗口，去抖结束前先存着
        self._pending_src: tuple[str, str, int] | None = None
        # 暂停记录的截止时间（monotonic 秒）。只有「粘贴」这种把内容
        # 临时塞进剪贴板去发 Ctrl+V 的动作才用，见 pause()
        self._pause_until = 0.0
        self.target_tab_id: int = 0      # 0 = 自动落到第一个标签

    # ---------------------------------------------------------------- 控制
    def start(self) -> None:
        if not self._started:
            self._cb.dataChanged.connect(self._on_changed)
            self._started = True

    def stop(self) -> None:
        if self._started:
            try:
                self._cb.dataChanged.disconnect(self._on_changed)
            except Exception:
                pass
            self._started = False

    @property
    def enabled(self) -> bool:
        return self._enabled

    def set_enabled(self, on: bool) -> None:
        self._enabled = bool(on)
        self.cfg["monitor_enabled"] = self._enabled

    def pause(self, ms: int) -> None:
        """接下来 ms 毫秒内的剪贴板变化一律不记录。

        只给「粘贴」用：粘贴必须先把内容写进剪贴板才能发 Ctrl+V，
        但那不是用户复制，事后还要还原，不该在历史里留下一条。
        从列表里复制（copy_current）**不走这里**，那条照旧入库。
        """
        self._pause_until = time.monotonic() + max(0, int(ms)) / 1000.0
        # 丢掉已经排上队的那次：不然 pause 期间排队的去抖会在解除后补记
        self._timer.stop()
        self._pending_src = None

    @property
    def paused(self) -> bool:
        return time.monotonic() < self._pause_until

    def note_macro_write(self, text: str) -> None:
        """宏/动作要往剪贴板写内容：这次写入的结果必须作为新条目入库。"""
        self._force_hash = storage.text_hash(text or "")
        self._force_pending = True

    def note_self_write(self, text: str) -> None:
        """自己往剪贴板写了一条**已经入库**的内容，告诉监听器别重复记。

        不是暂停：监听器照常响应这次变化，只是把内容指纹认成「上一条」，
        于是走「重复内容」那条静默分支——只响一声，不新增记录。
        """
        self._last_hash = storage.text_hash(text or "")

    # ---------------------------------------------------------------- 内部
    def _on_changed(self) -> None:
        if not self._enabled:
            return
        if self.paused:
            return
        # 剪贴板刚变的这一瞬间就把来源窗口记下来。
        # 等去抖结束（120ms 后）再取的话，用户可能已经切走了，
        # 来源程序会记成切过去的那个，不是真正复制的那个。
        self._pending_src = winutil.foreground_info()
        # 图片单独用更短的去抖：去抖是为了避开「同一份内容分几次写格式」，
        # 而图片重复写入的情况我们在 _image_item 里用像素指纹挡掉了，
        # 所以可以立刻读——不然一次截图要等 120ms 才开始处理，响得更晚。
        delay = int(self.cfg["debounce_ms"])
        try:
            md = self._cb.mimeData()
            if md is not None and md.hasImage() and not md.hasUrls():
                delay = min(delay, 30)
        except Exception:
            pass
        self._timer.start(delay)

    def _read(self, src=None, attempt: int = 0) -> None:
        md = self._cb.mimeData()
        if md is None:
            return

        if src is None:
            src, self._pending_src = self._pending_src, None
        app, title, _hwnd = src or winutil.foreground_info()
        # 这里**不排除自己**：从列表里双击复制/粘贴时，写进剪贴板的内容
        # 要照常被记一条，这样历史顶部就会出现刚取用的那条
        # （Clipdiary 就是这个行为，用户按这个习惯用了很多年）。
        ignore = [x.lower() for x in (self.cfg["ignore_apps"] or [])]
        if app and app.lower() in ignore:
            self.skipped.emit(f"忽略程序 {app}")
            return

        # 剪贴板宏 set_text 写回的内容：放行下面那条「同程序 1.2 秒去重」，
        # 让它正常作为新条目存进历史
        forced = self._force_pending or bool(self._force_hash)
        self._force_pending = False
        self._force_hash = ""

        # 有些工具（ATNSOFT Key Manager 的「文字上屏」之类）是这么干的：
        # 先把内容写进剪贴板 -> 发 Ctrl+V 粘贴 -> 再把剪贴板还原成原样。
        # 用户只做了一次操作，却会看到两三次剪贴板变化、响好几声。
        # 同一个程序在 1.2 秒内又改一次，就当同一次操作，直接忽略。
        now = time.monotonic()
        if (not forced and self._last_capture_app and app == self._last_capture_app
                and now - self._last_capture_ts < 1.2):
            logging.info("跳过：%s 在 %.2f 秒内又改了剪贴板（当作同一次操作）",
                         app, now - self._last_capture_ts)
            return

        item: Item | None = None
        try:
            item = self._build_item(md, app, title, forced)
        except Exception as e:
            self.skipped.emit(f"读取剪贴板失败: {e}")
            return
        if item is not None and forced:
            # 宏/触发器写回剪贴板生成的结果：打上标记，列表里橙底显示；
            # 来源直接写「剪贴板宏」，别再显示成当时前台那个程序
            item.macro_generated = 1
            item.src_app = "剪贴板宏"
            item.src_title = ""
        if item is not None and item.kind == KIND_FILES and attempt < 1:
            # 有些外壳命令（DOpus 的「复制文件名 F3」之类）是分两步写剪贴板的：
            # 先把文件列表放进去，隔一下才放文本。抓到第一步就会记成
            # 「已复制的文件列表」，所以等一拍再读一次，让文本有机会出现。
            QTimer.singleShot(
                250, lambda: self._read((app, title, 0), attempt + 1))
            return
        if item is None:
            # 有些程序（音速启动这类 .NET/OLE 程序）用「延迟渲染」放数据：
            # 复制那一刻数据还没生成，要等有人来取才给。这里用定时器延后
            # 再读几次——不要用 sleep 阻塞，那会把界面卡住。
            if attempt < 4 and self._may_have_text(md):
                QTimer.singleShot(
                    150 * (attempt + 1),
                    lambda: self._read((app, title, 0), attempt + 1))
                return
            # 静默丢弃最难查：某些程序（启动器之类）复制的是私有格式，
            # 里面既没有文本也没有图片。把格式名记下来，下次能直接看出原因。
            try:
                fmts = ", ".join(md.formats())
            except Exception:
                fmts = "?"
            self.skipped.emit(f"没有可用内容（程序 {app or '?'}，格式 {fmts}）")
            return

        # 同一内容连续两次（有些程序会重复写）
        if (not forced) and item.hash and item.hash == self._last_hash:
            # 文本重复：用户确实又按了一次复制，给个声音反馈
            # （界面收到 0 只响、不刷新）。图片重复基本都是截图工具连写几次，
            # 不该响——否则一次截图响好几声。
            if item.kind == KIND_TEXT:
                self.text_captured.emit(item.content or "", app, title,
                                        int(_hwnd or 0), int(self._last_item_id or 0))
            if item.kind != KIND_IMAGE:
                self.captured.emit(0, item.kind)
            return
        self._last_hash = item.hash

        # 与最近 N 条去重：重复则只把旧条目的时间刷新到最新
        # （宏/动作写回的结果是明确要留痕的，跳过去重直接新增）
        if item.hash and not forced:
            dupe = self.db.find_recent_dupe(item.tab_id, item.hash, self.cfg["dedupe_window"])
            if dupe:
                # 内容重复：把旧条目顶到最前，不新增记录。
                # sort_key 必须一起刷新——列表现在按它排序，只改 created 的话
                # 条目会留在原来的位置，看起来像「复制了没反应」。
                self.db.conn.execute(
                    "UPDATE items SET created=?, sort_key=? WHERE id=?",
                    (int(time.time()), self.db.next_sort_key(), dupe),
                )
                self.db.conn.commit()
                self._last_item_id = int(dupe)
                if item.kind == KIND_TEXT:
                    self.text_captured.emit(item.content or "", app, title,
                                            int(_hwnd or 0), int(dupe))
                # 图片重复不响：截图工具会连着写好几次同一张图
                if item.kind != KIND_IMAGE:
                    self.captured.emit(dupe, item.kind)
                return

        item.created = int(time.time())
        new_id = self.db.add_item(item)
        self._last_item_id = int(new_id or 0)
        self._last_capture_ts = time.monotonic()
        self._last_capture_app = app
        if item.kind == KIND_TEXT:
            self.text_captured.emit(item.content or "", app, title,
                                    int(_hwnd or 0), int(new_id or 0))
        self.captured.emit(new_id, item.kind)

    @staticmethod
    def _may_have_text(md) -> bool:
        """剪贴板里像是文本吗？用来决定值不值得延后重试。

        延迟渲染的程序常常「标了 text 格式但内容为空」，所以看格式名而不是
        看内容；只有像文本才重试，图片/文件不折腾。
        """
        try:
            if md.hasText():
                return True
            return any("text" in f.lower() or "string" in f.lower()
                       for f in md.formats())
        except Exception:
            return False

    def _build_item(self, md, app: str, title: str, force_text: bool = False) -> Item | None:
        cfg = self.cfg
        has_urls = md.hasUrls()
        has_text = md.hasText()
        text = md.text() if has_text else ""
        # Qt 偶尔会出现「有 text/plain 格式但取不到内容」的情况：
        # 比如音速启动那种 .NET 程序只放一个 System.String。
        # 这时直接读 Win32 剪贴板兜底。
        if not text.strip():
            fallback = winutil.clipboard_text()
            # 只有文件列表时，Qt 会往 CF_UNICODETEXT 里塞 file:/// 开头的 URL，
            # 那不是用户要的文本，别拿它把「复制文件」变成一条文本记录
            if fallback and fallback.strip() and not fallback.strip().lower().startswith("file://"):
                text = fallback
                has_text = True
        has_image = md.hasImage()
        # 只复制文件时，Qt 给的 text 就是 "file:///D:/..." 这种 URL 本身。
        # 那不是文本内容，得剔掉，否则「复制文件」会被记成一条文本记录。
        if has_urls and text.strip():
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            if lines and all(ln.lower().startswith("file://") for ln in lines):
                text = ""
                has_text = False
        rich = False
        html_text = ""
        try:
            if md.hasHtml():
                h = md.html()
                if looks_rich(h):
                    rich = True
                    # 把 HTML 源码一起存下来：光打个 is_html 标记的话，
                    # 粘贴时没东西可 setHtml，格式还是丢了
                    html_text = h
        except Exception:
            rich = False

        # 优先级：文本 > 文件 > 图片（图片可配到最前）
        # 注意文本要排在文件前面：外壳扩展（DOpus 的「复制文件名 F3」之类）
        # 会同时往剪贴板放文本和文件列表，旧版取的是文本。反过来会把
        # 「复制文件名」记成一条「已复制的文件列表」，很反直觉。
        files: list[str] = []
        if has_urls and cfg["capture_files"]:
            files = [u.toLocalFile() for u in md.urls() if u.toLocalFile()]

        def file_item() -> Item | None:
            if not files:
                return None
            # 记一下当时的原始状态：有些外壳命令是分两步写剪贴板的
            # （先文件列表、后文本），排查「复制文件名却记成文件列表」要靠它
            logging.info("记录为文件列表: hasText=%s text=%r formats=%s",
                         has_text, text[:60], md.formats())
            payload = json.dumps(files, ensure_ascii=False)
            # 标题照旧版的写法：「已复制的文件列表：   完整路径」
            head = f"已复制的文件列表：   {files[0]}"
            if len(files) > 1:
                head += f" 等 {len(files)} 个"
            return Item(
                tab_id=self._current_tab(),
                kind=KIND_FILES,
                title=head[:200],
                content=payload,
                src_app=app,
                src_title=title,
                hash=storage.text_hash(payload),
            )

        image_first = cfg.get("capture_priority", "text_first") == "image_first"

        if not image_first:
            if has_text and cfg["capture_text"] and (force_text or has_content(text)):
                return self._text_item(text, app, title, rich, html_text)
            if files:
                return file_item()
            if has_image and cfg["capture_images"]:
                return self._image_item(md.imageData(), app, title)
        else:
            if has_image and cfg["capture_images"]:
                return self._image_item(md.imageData(), app, title)
            if has_text and cfg["capture_text"] and (force_text or has_content(text)):
                return self._text_item(text, app, title, rich, html_text)
            if files:
                return file_item()
        return None

    def _text_item(self, text: str, app: str, title: str, is_html: bool = False,
                   html_text: str = "") -> Item | None:
        limit = int(self.cfg["max_text_kb"]) * 1024
        if len(text.encode("utf-8", "ignore")) > limit:
            self.skipped.emit("文本超过大小上限")
            return None
        # 这里**不做**「文本看着像文件路径就转成文件条目」的判断。
        # DOpus 的 COPYNAMES=unc、右键「复制为路径」这类操作，本意就是把
        # 路径当文本拿走；转成文件条目反而看不出是文本，粘贴行为也变了。
        # 真的复制文件时剪贴板里有文件列表（hasUrls），那条路已经处理了。

        # 标题用整段压平（换行和连续空白 → 单个空格），不取首行：
        # 多选合并出来的内容只显示第一行的话，列表里和原始那一条长得一模一样，
        # 根本分不清哪条是合并结果。Clipdiary 也是整段显示。
        flat = " ".join(text.split())
        if not flat:
            # 全是空白字符（例如一串全角空格）：标题得给个能看出是什么的写法
            flat = f"（空白字符 {len(text)} 个）" if text else "（空）"
        return Item(
            tab_id=self._current_tab(),
            kind=KIND_TEXT,
            title=flat[:200],
            content=text,
            src_app=app,
            src_title=title,
            is_html=1 if is_html else 0,
            html=html_text if is_html else "",
            hash=storage.text_hash(text),
        )

    def _image_item(self, image_data, app: str, title: str) -> Item | None:
        if isinstance(image_data, QPixmap):
            img: QImage = image_data.toImage()
        else:
            img = image_data
        if img is None or img.isNull():
            return None
        if img.width() < 2 or img.height() < 2:
            return None
        # 先用原始像素算个指纹（比编码快得多），用来判断「是不是刚存过同一张」。
        # 这样能在编码/落盘之前就把提示音响出来——旧版是立刻响的，
        # 我们等到缩略图做完才响，听感上就是慢半拍。
        raw_hash = storage.bytes_hash(bytes(img.constBits()))
        if raw_hash == self._last_raw_hash:
            # 同一张图又写了一遍：不重复存、不响，只把 hash 带回去让
            # _read 把旧条目顶到最前（和它自己的 hash 一致，走静默分支）
            return Item(
                tab_id=self._current_tab(),
                kind=KIND_IMAGE,
                title=f"Image {img.width()}×{img.height()}",
                content="",
                img_path="",
                thumb_path="",
                img_w=img.width(),
                img_h=img.height(),
                img_bytes=0,
                src_app=app,
                src_title=title,
                hash=self._last_img_hash,
            )
        self._last_raw_hash = raw_hash
        self.capture_pending.emit()     # 先响，再去编码/落盘/做缩略图
        buf = QBuffer()
        buf.open(QIODevice.WriteOnly)
        # 存 JPEG：截图本来就是临时用的图，PNG 编码还慢（1080p 要 170ms），
        # 这一项就是「截图后要等一下才响」的大头
        img.save(buf, "JPG", 92)
        jpg = bytes(buf.data())
        buf.close()
        if not jpg:
            return None
        h = storage.bytes_hash(jpg)
        # 同一张图短时间内被重复写入（截图工具很常见）就别再落一份文件了。
        # 只把 hash 带回去，交给 _read 里的去重逻辑把旧条目顶到最前。
        # 注意 dedupe_window 默认是 0（不去重），所以这里还要单独比一次
        # _last_hash，否则连写的几次会各存一份同样的图。
        if h == self._last_hash or self.db.find_recent_dupe(
                self._current_tab(), h, self.cfg["dedupe_window"]):
            return Item(
                tab_id=self._current_tab(),
                kind=KIND_IMAGE,
                title=f"Image {img.width()}×{img.height()}",
                content="",
                img_path="",
                thumb_path="",
                img_w=img.width(),
                img_h=img.height(),
                img_bytes=len(jpg),
                src_app=app,
                src_title=title,
                hash=h,
            )
        self.capture_pending.emit()     # 先响，再去落盘/做缩略图
        self._last_img_hash = h
        path, w, h_, size = storage.save_jpg(jpg)
        thumb = storage.make_thumb(path)
        return Item(
            tab_id=self._current_tab(),
            kind=KIND_IMAGE,
            title=f"Image {w}×{h_}",
            content="",
            img_path=path,
            thumb_path=thumb,
            img_w=w,
            img_h=h_,
            img_bytes=size,
            src_app=app,
            src_title=title,
            hash=h,
        )

    def _current_tab(self) -> int:
        if self.target_tab_id:
            return self.target_tab_id
        tabs = self.db.tabs()
        return int(tabs[0]["id"]) if tabs else 1
