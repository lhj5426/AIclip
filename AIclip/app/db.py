"""SQLite 数据层。

设计要点
--------
* 单一 items 表 + tab_id 分库，避免像 Clipdiary 那样每个分类一个 .db 文件
  （跨库搜索是它最大的硬伤）。
* 图片不存进数据库，只存文件路径 + 尺寸 + 字节数。数据库保持轻量，
  缩略图单独缓存，列表滚动时零解码开销。
* 搜索走 LIKE。实测 3~5 万条量级在 SQLite 上是 20~50ms，比维护一套
  FTS5 同步触发器可靠得多（trigram 分词器还要求 ≥3 字符，中文两字词搜不了）。
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from .config import DB_PATH

KIND_FOLDER = 0        # 文件夹节点（片段库的树形结构靠它撑起来）
KIND_TEXT = 1
KIND_IMAGE = 2
KIND_FILES = 3
KIND_LINK = 4          # 虚拟类型：库里仍存为 kind=1 + is_link=1，仅供界面过滤用

KIND_LABEL = {
    KIND_FOLDER: "文件夹", KIND_TEXT: "文本", KIND_IMAGE: "图片",
    KIND_FILES: "文件", KIND_LINK: "链接",
}

# 链接判定：整条内容全部由 URL / 裸域名组成才算，避免把「含链接的长文本」误判成链接
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://\S+$")
_WWW_RE = re.compile(r"^www\.\S+$", re.I)
_DOMAIN_RE = re.compile(
    r"^(?:[a-zA-Z0-9](?:[a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,}"
    r"(?::\d+)?(?:/\S*)?$"
)


# 这些扩展名看起来像域名（compmgmt.msc、train.yaml），其实是文件名，不能算链接
_FILE_EXTS = {
    "msc", "exe", "dll", "sys", "txt", "md", "json", "yaml", "yml", "py", "pyw",
    "js", "ts", "bat", "cmd", "ps1", "log", "zip", "rar", "7z", "tar", "gz",
    "png", "jpg", "jpeg", "gif", "bmp", "webp", "svg", "ico", "pdf",
    "doc", "docx", "xls", "xlsx", "ppt", "pptx", "csv", "xml", "ini", "cfg", "toml",
    "mp4", "mkv", "avi", "mov", "wav", "mp3", "flac", "sdb", "db",
    "pth", "ckpt", "safetensors", "onnx", "pt", "bin", "apk", "ipa", "iso", "img",
}


def calc_is_link(text: str) -> int:
    s = (text or "").strip()
    if not s or len(s) > 4000:
        return 0
    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    if not lines or len(lines) > 30:
        return 0
    for ln in lines:
        if " " in ln:
            return 0
        if _SCHEME_RE.match(ln) or _WWW_RE.match(ln):
            continue
        if _DOMAIN_RE.match(ln):
            ext = ln.rsplit(".", 1)[-1].lower().split("/")[0].split(":")[0]
            if ext in _FILE_EXTS:
                return 0
            continue
        return 0
    return 1

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS tabs (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    name     TEXT    NOT NULL UNIQUE,
    pos      INTEGER NOT NULL DEFAULT 1000,
    readonly INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    tab_id      INTEGER NOT NULL DEFAULT 1,
    kind        INTEGER NOT NULL DEFAULT 1,
    title       TEXT    NOT NULL DEFAULT '',
    content     TEXT    NOT NULL DEFAULT '',
    -- 富文本的 HTML 源码；content 里同时存一份纯文本供搜索和纯文本粘贴
    html        TEXT    NOT NULL DEFAULT '',
    img_path    TEXT    NOT NULL DEFAULT '',
    thumb_path  TEXT    NOT NULL DEFAULT '',
    img_w       INTEGER NOT NULL DEFAULT 0,
    img_h       INTEGER NOT NULL DEFAULT 0,
    img_bytes   INTEGER NOT NULL DEFAULT 0,
    src_app     TEXT    NOT NULL DEFAULT '',
    src_title   TEXT    NOT NULL DEFAULT '',
    hash        TEXT    NOT NULL DEFAULT '',
    is_link     INTEGER NOT NULL DEFAULT 0,
    -- 剪贴板里同时带了 text/html（富文本），界面上用 HTML 图标区分
    is_html     INTEGER NOT NULL DEFAULT 0,
    -- 父节点 id，0 = 根。片段库用它做树形结构（文件夹套条目）
    parent_id   INTEGER NOT NULL DEFAULT 0,
    starred     INTEGER NOT NULL DEFAULT 0,
    created     INTEGER NOT NULL DEFAULT 0,
    -- 列表排序键。created 只有整秒精度，同一秒写入的多条完全并列，
    -- 上下移动就找不到「相邻的那一条」。这里存浮点秒，保证唯一。
    sort_key    REAL    NOT NULL DEFAULT 0,
    accessed    INTEGER NOT NULL DEFAULT 0,
    paste_count INTEGER NOT NULL DEFAULT 0,
    -- 1 = 这条是宏/触发器写回剪贴板生成的结果（不是人手复制的），列表里用橙底标出
    macro_generated INTEGER NOT NULL DEFAULT 0,
    -- 多标签：逗号分隔（如「工作,素材」），空 = 没有标签
    tags        TEXT    NOT NULL DEFAULT '',
    -- 星标用的是哪个标签（星标体系：星标分类 = 标签），空 = 未星标
    star_tag    TEXT    NOT NULL DEFAULT ''
);
"""

# 索引单独一段，必须在 _upgrade_schema() 补完列之后再建。
# 老库的 items 表已经存在但没有 sort_key 列，如果索引跟 CREATE TABLE
# 一起 executescript，会在建 idx_items_tab_sk 时直接报
# 「no such column: sort_key」——启动即崩。
# 索引名带 _sk：老库里 idx_items_tab 建在 created 上，
# CREATE INDEX IF NOT EXISTS 遇到同名不会重建，只能换名字建新的。
INDEX_SCHEMA = """
-- 不带 tab_id 的查询（快捷选择浮窗 / 粘贴菜单 / 历史刷新）按 sort_key 排序：
-- 没有这个单列索引时会退化成全表扫描 + 临时排序，历史大了要好几秒
CREATE INDEX IF NOT EXISTS idx_items_sk       ON items(sort_key DESC);
CREATE INDEX IF NOT EXISTS idx_items_tab_sk   ON items(tab_id, sort_key DESC);
CREATE INDEX IF NOT EXISTS idx_items_kind_sk  ON items(tab_id, kind, sort_key DESC);
CREATE INDEX IF NOT EXISTS idx_items_star_sk  ON items(tab_id, starred, sort_key DESC);
CREATE INDEX IF NOT EXISTS idx_items_src      ON items(tab_id, src_app);
CREATE INDEX IF NOT EXISTS idx_items_hash     ON items(hash);
"""


@dataclass
class Item:
    id: int = 0
    tab_id: int = 1
    kind: int = KIND_TEXT
    title: str = ""
    content: str = ""
    html: str = ""
    img_path: str = ""
    thumb_path: str = ""
    img_w: int = 0
    img_h: int = 0
    img_bytes: int = 0
    src_app: str = ""
    src_title: str = ""
    hash: str = ""
    is_link: int = 0
    is_html: int = 0
    parent_id: int = 0
    starred: int = 0
    created: int = 0
    sort_key: float = 0.0
    accessed: int = 0
    paste_count: int = 0
    macro_generated: int = 0   # 1 = 宏/触发器生成的结果（列表橙底标出）
    tags: str = ""             # 多标签，逗号分隔
    star_tag: str = ""         # 星标所属标签（空 = 普通星标/未星标）
    # 运行时标记：这条来自哪个库（跨库搜索时用）。不存进数据库。
    db_file: str = ""
    # 运行时标记：树形显示用的层级 / 有没有子项 / 是否折叠
    depth: int = 0
    has_children: bool = False
    collapsed: bool = False
    slot: str = ""          # 行首序号（只有历史库的根节点有）
    is_last: bool = False   # 同层里是不是最后一个（决定 └ 还是 ├）
    # 每层祖先「后面还有兄弟吗」，有就要画竖线。画树形连接线用
    tree_lines: list = field(default_factory=list)

    @property
    def kind_label(self) -> str:
        return KIND_LABEL.get(self.kind, "?")

    @property
    def time_text(self) -> str:
        return time.strftime("%m-%d %H:%M", time.localtime(self.created))

    @property
    def size_text(self) -> str:
        if self.kind == KIND_IMAGE:
            return f"{self.img_w}×{self.img_h}"
        n = len(self.content)
        if n < 1024:
            return f"{n} 字"
        return f"{n / 1024:.1f} KB"

    def tag_list(self) -> list[str]:
        return [t for t in (self.tags or "").split(",") if t]

    def tags_prefix(self) -> str:
        """列表副标题里的标签前缀： [工作] [素材]  ·  """
        ts = self.tag_list()
        if not ts:
            return ""
        return " ".join(f"[{t}]" for t in ts) + "  ·  "

    def subtitle_meta(self) -> str:
        """图片行底部那行：ID · 来源 · 分辨率 · 时间。"""
        bits: list[str] = []
        if self.id:
            bits.append(f"#{self.id}")
        if self.kind == KIND_IMAGE:
            bits.append(f"{self.img_w}×{self.img_h}")
        if self.src_app:
            bits.append(f"来自 {self.src_app}")
        bits.append(self.time_text)
        # 不再显示「用过 N 次」：绝大多数都是 1 次，纯噪声
        return self.tags_prefix() + "  ·  ".join(bits)

    def subtitle(self) -> str:
        """列表第二行的灰色说明（开头带 #ID）。"""
        bits: list[str] = []
        if self.id:
            bits.append(f"#{self.id}")
        if self.kind == KIND_IMAGE:
            bits.append(f"{self.img_w}×{self.img_h}")
        elif self.kind == KIND_FILES:
            try:
                files = json.loads(self.content or "[]")
                bits.append(f"{len(files)} 个文件")
            except Exception:
                bits.append("文件列表")
        if self.src_app:
            bits.append(f"来自 {self.src_app}")
        bits.append(self.time_text)
        # 不再显示「用过 N 次」：绝大多数都是 1 次，纯噪声
        return self.tags_prefix() + "  ·  ".join(bits)


def _connect(path: Path = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    # 每个标签都是一个独立连接，7 个标签默认就占 7×2MB 页缓存。
    # 库本身才几十 KB，1MB 完全够，省下的都是常驻内存。
    conn.execute("PRAGMA cache_size=-1000")
    return conn


class Database:
    def __init__(self, path: Path = DB_PATH):
        self.path = path
        self.conn = _connect(path)
        self.conn.executescript(SCHEMA)
        self.conn.commit()
        self._upgrade_schema()
        self.conn.executescript(INDEX_SCHEMA)
        self.conn.commit()
        self._ensure_default_tabs()

    def _upgrade_schema(self) -> None:
        """老库升级：补列并回填历史数据。"""
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(items)")}
        if "is_link" not in cols:
            self.conn.execute(
                "ALTER TABLE items ADD COLUMN is_link INTEGER NOT NULL DEFAULT 0"
            )
            self.conn.commit()
        if "sort_key" not in cols:
            self.conn.execute(
                "ALTER TABLE items ADD COLUMN sort_key REAL NOT NULL DEFAULT 0"
            )
            self.conn.commit()
        if "parent_id" not in cols:
            self.conn.execute(
                "ALTER TABLE items ADD COLUMN parent_id INTEGER NOT NULL DEFAULT 0"
            )
            self.conn.commit()
        if "is_html" not in cols:
            self.conn.execute(
                "ALTER TABLE items ADD COLUMN is_html INTEGER NOT NULL DEFAULT 0"
            )
            self.conn.commit()
        if "html" not in cols:
            self.conn.execute(
                "ALTER TABLE items ADD COLUMN html TEXT NOT NULL DEFAULT ''"
            )
            self.conn.commit()
        if "macro_generated" not in cols:
            self.conn.execute(
                "ALTER TABLE items ADD COLUMN macro_generated INTEGER NOT NULL DEFAULT 0"
            )
            self.conn.commit()
        if "tags" not in cols:
            self.conn.execute(
                "ALTER TABLE items ADD COLUMN tags TEXT NOT NULL DEFAULT ''"
            )
            self.conn.commit()
        if "star_tag" not in cols:
            self.conn.execute(
                "ALTER TABLE items ADD COLUMN star_tag TEXT NOT NULL DEFAULT ''"
            )
            self.conn.commit()

        # 回填排序键：created - id*1e-6
        # 减掉 id 的百万分之一，是为了让同一秒写入的多条也能分出先后。
        # 取「减」不是「加」：老库的 created DESC 排序里，同秒条目实际按 rowid
        # 升序显示，减掉 id 后 id 小的 sort_key 更大、仍排在前面，视觉顺序不变。
        # 只在 sort_key 还是 0（从没写过）时跑一次，之后不再动。
        if self.conn.execute("SELECT COUNT(*) FROM items WHERE sort_key=0").fetchone()[0]:
            self.conn.execute(
                "UPDATE items SET sort_key = created - id * 0.000001 WHERE sort_key = 0"
            )
            self.conn.commit()

        # 回填：只处理还没判定过的文本条目
        rows = self.conn.execute(
            "SELECT id, content FROM items WHERE kind=? AND is_link=0 AND content<>''",
            (KIND_TEXT,),
        ).fetchall()
        upd = [(calc_is_link(r[1]), r[0]) for r in rows]
        upd = [u for u in upd if u[0]]
        if upd:
            self.conn.executemany("UPDATE items SET is_link=? WHERE id=?", upd)
            self.conn.commit()

    # ------------------------------------------------------------ tabs
    def _ensure_default_tabs(self) -> None:
        if self.conn.execute("SELECT COUNT(*) FROM tabs").fetchone()[0]:
            return
        for i, name in enumerate(("历史",)):
            self.conn.execute(
                "INSERT INTO tabs(name, pos) VALUES(?,?)", (name, (i + 1) * 1000)
            )
        self.conn.commit()

    def tabs(self) -> list[sqlite3.Row]:
        return list(
            self.conn.execute("SELECT * FROM tabs ORDER BY pos, id").fetchall()
        )

    def add_tab(self, name: str) -> int:
        name = name.strip()
        if not name:
            raise ValueError("名称不能为空")
        pos = (
            self.conn.execute("SELECT COALESCE(MAX(pos),0)+1000 FROM tabs").fetchone()[0]
        )
        cur = self.conn.execute(
            "INSERT INTO tabs(name,pos) VALUES(?,?)", (name, pos)
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def rename_tab(self, tab_id: int, name: str) -> None:
        self.conn.execute("UPDATE tabs SET name=? WHERE id=?", (name.strip(), tab_id))
        self.conn.commit()

    def delete_tab(self, tab_id: int) -> list[str]:
        """删除标签及其条目，返回需要清理的图片文件路径。

        之前只删 items 行不删文件，删掉一个装截图的标签后，原图和缩略图
        会整批留在 data/images 里变成谁也引用不到的孤儿文件。
        """
        if len(self.tabs()) <= 1:
            raise ValueError("至少要保留一个标签")
        rows = self.conn.execute(
            "SELECT img_path, thumb_path FROM items WHERE tab_id=?", (tab_id,)
        ).fetchall()
        self.conn.execute("DELETE FROM items WHERE tab_id=?", (tab_id,))
        self.conn.execute("DELETE FROM tabs WHERE id=?", (tab_id,))
        self.conn.commit()
        return _collect_paths(rows)

    def move_tab(self, tab_id: int, delta: int) -> None:
        rows = self.tabs()
        idx = next((i for i, r in enumerate(rows) if r["id"] == tab_id), None)
        if idx is None:
            return
        new_idx = idx + delta
        if not (0 <= new_idx < len(rows)):
            return
        rows[idx], rows[new_idx] = rows[new_idx], rows[idx]
        for i, r in enumerate(rows):
            self.conn.execute("UPDATE tabs SET pos=? WHERE id=?", ((i + 1) * 1000, r["id"]))
        self.conn.commit()

    # ----------------------------------------------------------- items
    def add_item(self, item: Item) -> int:
        # 文本条目自动判定是不是链接
        if item.kind == KIND_TEXT and not item.is_link:
            item.is_link = calc_is_link(item.content)
        item.created = item.created or int(time.time())
        if not item.sort_key:
            # 新条目一律排最前。这里不能直接用 time.time()：Windows 上
            # 连续调用可能拿到同一个值（精度不够），两条并列就又回到
            # 「上移找不到邻居」的老问题。next_sort_key() 保证严格递增。
            # 迁移历史数据时必须由调用方显式传 sort_key，否则顺序会被打乱
            # （见 tools/migrate_clipdiary.py）。
            item.sort_key = self.next_sort_key()
        cur = self.conn.execute(
            """INSERT INTO items
               (tab_id,kind,title,content,html,img_path,thumb_path,img_w,img_h,
                img_bytes,src_app,src_title,hash,is_link,is_html,parent_id,starred,
                created,sort_key,accessed,paste_count,macro_generated,tags,star_tag)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                item.tab_id, item.kind, item.title, item.content, item.html, item.img_path,
                item.thumb_path, item.img_w, item.img_h, item.img_bytes,
                item.src_app, item.src_title, item.hash, item.is_link, item.is_html,
                item.parent_id, item.starred, item.created, item.sort_key,
                item.accessed, item.paste_count, int(item.macro_generated or 0),
                item.tags or "", item.star_tag or "",
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_item(self, item_id: int) -> Item | None:
        row = self.conn.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
        return Item(**dict(row)) if row else None

    def find_recent_dupe(self, tab_id: int, content_hash: str, window: int = 30) -> int | None:
        """在最近 window 条里找同内容的条目。

        window <= 0 表示不查重：每次复制都新增一条。Clipdiary 就是这个行为，
        从列表里取用一条，历史顶部就会多出一条同样的，旧的还留着。
        """
        if not content_hash or window <= 0:
            return None
        row = self.conn.execute(
            """SELECT id FROM (
                   SELECT id, hash FROM items WHERE tab_id=?
                   ORDER BY sort_key DESC LIMIT ?
               ) WHERE hash=? LIMIT 1""",
            (tab_id, int(window), content_hash),
        ).fetchone()
        return int(row["id"]) if row else None

    def set_sort_key(self, item_id: int, sk: float) -> None:
        """直接改排序键。拖拽排序用：算好目标位置的中间值塞进来。"""
        self.conn.execute("UPDATE items SET sort_key=? WHERE id=?", (float(sk), item_id))
        self.conn.commit()

    def prev_sort_key(self) -> float:
        """比现有最小 sort_key 再小一点，用来把条目塞到列表最末。

        片段库（pin 等）的顺序是用户自己排的，新建的片段应该接在最后。
        """
        mn = self.conn.execute(
            "SELECT COALESCE(MIN(sort_key), 0) FROM items").fetchone()[0]
        return float(mn or 0) - 0.001

    def next_sort_key(self) -> float:
        """比现有最大 sort_key 再大一点，用来把条目顶到列表最前。

        取 max(当前时间, 最大值 + 0.001)：系统时间被回拨过也照样能顶上去。
        """
        mx = self.conn.execute("SELECT COALESCE(MAX(sort_key), 0) FROM items").fetchone()[0]
        return max(time.time(), float(mx or 0) + 0.001)

    def bump_to_top(self, item_id: int) -> None:
        """把一条已有记录挪到列表最前（时间也一并刷新）。

        这是「取用后置顶」用的：只改位置，不新增记录。
        树形里子条目也跟着走——它们的 sort_key 必须一起动，否则
        父条目上去了、子条目还留在原来的位置，树就散了。
        """
        key = self.next_sort_key()
        self.conn.execute(
            "UPDATE items SET created=?, sort_key=? WHERE id=?",
            (int(time.time()), key, item_id),
        )
        kids = self.conn.execute(
            "SELECT id FROM items WHERE parent_id=?", (item_id,)).fetchall()
        k = key
        for row in kids:
            k += 0.001
            self.conn.execute(
                "UPDATE items SET created=?, sort_key=? WHERE id=?",
                (int(time.time()), k, int(row[0])),
            )
        self.conn.commit()

    def query(
        self,
        tab_id: int | None = None,
        text: str = "",
        kinds: Sequence[int] | None = None,
        src_app: str = "",
        since: int = 0,
        until: int = 0,
        starred_only: bool = False,
        disk_only: bool = False,
        tag: str = "",
        star_tag: str = "",
        star_untagged: bool = False,
        order_newest: bool = True,
        limit: int = 5000,
        offset: int = 0,
    ) -> list[Item]:
        where: list[str] = []
        args: list[Any] = []
        if tab_id is not None:
            where.append("tab_id=?")
            args.append(tab_id)
        if kinds:
            # 文件夹永远带上：过滤掉文件夹的话，树形结构会散成一片
            if kinds == [KIND_LINK]:
                where.append("((kind=? AND is_link=1) OR kind=?)")
                args.extend([KIND_TEXT, KIND_FOLDER])
            elif kinds == [KIND_TEXT]:
                where.append("((kind=? AND is_link=0) OR kind=?)")
                args.extend([KIND_TEXT, KIND_FOLDER])
            else:
                where.append("(kind IN (%s) OR kind=?)" % ",".join("?" * len(kinds)))
                args.extend(list(kinds) + [KIND_FOLDER])
        if src_app:
            where.append("src_app=?")
            args.append(src_app)
        if since:
            where.append("created>=?")
            args.append(since)
        if until:
            where.append("created<=?")
            args.append(until)
        if starred_only:
            where.append("starred=1")
        if star_tag:
            where.append("starred=1 AND star_tag=?")
            args.append(star_tag)
        if star_untagged:
            where.append("starred=1 AND (star_tag='' OR star_tag IS NULL)")
        if tag:
            where.append("instr(',' || tags || ',', ?) > 0")
            args.append("," + tag + ",")
        if disk_only:
            # 「硬盘」分类：正文/标题是本地磁盘路径的文本（E://xxx、F://A01 这种）。
            # 盘符字母 + 冒号 + 反斜杠开头；文件夹照旧带上，树的层级才不会散。
            where.append(
                f"((kind={KIND_TEXT} AND is_link=0 AND ("
                "ltrim(content, ' '||char(9)||char(10)||char(13)) GLOB '[A-Za-z]:\\*'"
                " OR ltrim(title, ' '||char(9)||char(10)||char(13)) GLOB '[A-Za-z]:\\*'"
                f")) OR kind={KIND_FOLDER})")
        if text.strip():
            # 多关键词：全部命中才算（AND），每个词在标题/正文/窗口标题/来源程序里
            # 任一处出现；看起来像日期时间的词，额外去比创建时间
            for kw in text.split():
                pat = "%" + _esc(kw) + "%"
                cond = (
                    "(title LIKE ? ESCAPE '\\' OR content LIKE ? ESCAPE '\\'"
                    " OR src_title LIKE ? ESCAPE '\\' OR src_app LIKE ? ESCAPE '\\'"
                )
                args.extend([pat, pat, pat, pat])
                extra, extra_args = _time_cond(kw, pat)
                if extra:
                    cond += extra
                    args.extend(extra_args)
                where.append(cond + ")")
        sql = "SELECT * FROM items"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY sort_key " + ("DESC" if order_newest else "ASC")
        sql += " LIMIT ? OFFSET ?"
        args.extend([limit, offset])
        return [Item(**dict(r)) for r in self.conn.execute(sql, args).fetchall()]

    def has_content(self, text: str) -> bool:
        """库里有没有正文/标题正好等于 text 的文本条目（宏里查历史用）。"""
        if not text:
            return False
        row = self.conn.execute(
            "SELECT 1 FROM items WHERE kind=? AND (content=? OR title=?) LIMIT 1",
            (KIND_TEXT, text, text),
        ).fetchone()
        return row is not None

    def count_filtered(
        self,
        tab_id: int | None = None,
        text: str = "",
        kinds: Sequence[int] | None = None,
        src_app: str = "",
        starred_only: bool = False,
        disk_only: bool = False,
        tag: str = "",
        star_tag: str = "",
        star_untagged: bool = False,
    ) -> int:
        """与 query 相同的过滤条件，只返回总数（分页要显示"共 N 条"）。"""
        where: list[str] = []
        args: list[Any] = []
        if tab_id is not None:
            where.append("tab_id=?")
            args.append(tab_id)
        if kinds:
            if kinds == [KIND_LINK]:
                where.append("((kind=? AND is_link=1) OR kind=?)")
                args.extend([KIND_TEXT, KIND_FOLDER])
            elif kinds == [KIND_TEXT]:
                where.append("((kind=? AND is_link=0) OR kind=?)")
                args.extend([KIND_TEXT, KIND_FOLDER])
            else:
                where.append("(kind IN (%s) OR kind=?)" % ",".join("?" * len(kinds)))
                args.extend(list(kinds) + [KIND_FOLDER])
        if src_app:
            where.append("src_app=?")
            args.append(src_app)
        if starred_only:
            where.append("starred=1")
        if star_tag:
            where.append("starred=1 AND star_tag=?")
            args.append(star_tag)
        if star_untagged:
            where.append("starred=1 AND (star_tag='' OR star_tag IS NULL)")
        if tag:
            where.append("instr(',' || tags || ',', ?) > 0")
            args.append("," + tag + ",")
        if disk_only:
            where.append(
                f"((kind={KIND_TEXT} AND is_link=0 AND ("
                "ltrim(content, ' '||char(9)||char(10)||char(13)) GLOB '[A-Za-z]:\\*'"
                " OR ltrim(title, ' '||char(9)||char(10)||char(13)) GLOB '[A-Za-z]:\\*'"
                f")) OR kind={KIND_FOLDER})")
        if text.strip():
            for kw in text.split():
                pat = "%" + _esc(kw) + "%"
                cond = (
                    "(title LIKE ? ESCAPE '\\' OR content LIKE ? ESCAPE '\\'"
                    " OR src_title LIKE ? ESCAPE '\\' OR src_app LIKE ? ESCAPE '\\'"
                )
                args.extend([pat, pat, pat, pat])
                extra, extra_args = _time_cond(kw, pat)
                if extra:
                    cond += extra
                    args.extend(extra_args)
                where.append(cond + ")")
        sql = "SELECT COUNT(*) FROM items"
        if where:
            sql += " WHERE " + " AND ".join(where)
        return int(self.conn.execute(sql, args).fetchone()[0])

    def count(self, tab_id: int | None = None) -> int:
        if tab_id is None:
            return int(self.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0])
        return int(
            self.conn.execute(
                "SELECT COUNT(*) FROM items WHERE tab_id=?", (tab_id,)
            ).fetchone()[0]
        )

    def star_default_count(self) -> int:
        """没有分类标签的普通星标条数。"""
        row = self.conn.execute(
            "SELECT COUNT(*) FROM items WHERE starred=1 AND (star_tag='' OR star_tag IS NULL)"
        ).fetchone()
        return int(row[0] or 0)

    def star_tags(self) -> list[tuple[str, int]]:
        """星标用到的标签及条数（按条数多到少）。"""
        rows = self.conn.execute(
            "SELECT star_tag, COUNT(*) c FROM items WHERE starred=1 AND star_tag<>''"
            " GROUP BY star_tag ORDER BY c DESC, star_tag"
        ).fetchall()
        return [(r[0], int(r[1])) for r in rows]

    def all_tags(self, tab_id: int | None = None) -> list[tuple[str, int]]:
        """库里用过的所有标签及条数，按条数多的排前面。"""
        sql = "SELECT tags FROM items WHERE tags<>''"
        args: list[Any] = []
        if tab_id is not None:
            sql += " AND tab_id=?"
            args.append(tab_id)
        counts: dict[str, int] = {}
        for (raw,) in self.conn.execute(sql, args).fetchall():
            for t in str(raw or "").split(","):
                if t:
                    counts[t] = counts.get(t, 0) + 1
        return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))

    def sources(self, tab_id: int | None = None) -> list[tuple[str, int]]:
        sql = "SELECT src_app, COUNT(*) c FROM items WHERE src_app<>''"
        args: list[Any] = []
        if tab_id is not None:
            sql += " AND tab_id=?"
            args.append(tab_id)
        sql += " GROUP BY src_app ORDER BY c DESC"
        return [(r[0], r[1]) for r in self.conn.execute(sql, args).fetchall()]

    def update_item(self, item_id: int, **fields: Any) -> None:
        if not fields:
            return
        allowed = {
            "title", "content", "starred", "tab_id", "img_path", "thumb_path",
            "img_w", "img_h", "img_bytes", "kind", "parent_id", "html", "is_html",
            "tags", "star_tag",
        }
        sets, args = [], []
        for k, v in fields.items():
            if k in allowed:
                sets.append(f"{k}=?")
                args.append(v)
        if not sets:
            return
        # 正文被改过：链接判定和内容指纹必须一起更新。
        # 否则把一条文本编辑成 URL 后，它仍然留在「文本」分类里、
        # 「链接」里搜不到；hash 还指向旧内容，去重时会把改过的条目
        # 当成原文顶到最前，用户看到的内容和复制的内容对不上。
        if "content" in fields:
            row = self.conn.execute(
                "SELECT kind FROM items WHERE id=?", (item_id,)
            ).fetchone()
            if row is not None and int(row["kind"]) == KIND_TEXT:
                text = str(fields["content"] or "")
                sets.append("is_link=?")
                args.append(calc_is_link(text))
                if "html" not in fields:
                    sets.append("is_html=?")
                    args.append(0)
                sets.append("hash=?")
                args.append(_md5(text))
        args.append(item_id)
        self.conn.execute(f"UPDATE items SET {','.join(sets)} WHERE id=?", args)
        self.conn.commit()

    def mark_used(self, item_id: int) -> None:
        self.conn.execute(
            "UPDATE items SET accessed=?, paste_count=paste_count+1 WHERE id=?",
            (int(time.time()), item_id),
        )
        self.conn.commit()

    def delete_items(self, ids: Iterable[int]) -> list[str]:
        """删除记录，返回需要清理的图片文件路径。

        星标条目在这里兜底保护：SQL 层只删 starred=0 的，任何调用方都删不掉星标。
        """
        ids = list(ids)
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        rows = self.conn.execute(
            f"SELECT img_path, thumb_path FROM items WHERE id IN ({marks}) AND starred=0",
            ids,
        ).fetchall()
        self.conn.execute(
            f"DELETE FROM items WHERE id IN ({marks}) AND starred=0", ids
        )
        self.conn.commit()
        return _collect_paths(rows)

    def clear_tab(self, tab_id: int, keep_starred: bool = True) -> list[str]:
        cond = "AND starred=0" if keep_starred else ""
        rows = self.conn.execute(
            f"SELECT img_path, thumb_path FROM items WHERE tab_id=? {cond}", (tab_id,)
        ).fetchall()
        self.conn.execute(f"DELETE FROM items WHERE tab_id=? {cond}", (tab_id,))
        self.conn.commit()
        return _collect_paths(rows)

    def trim(self, tab_id: int, max_items: int) -> list[str]:
        """超出上限时删最旧的（星标永不删）。"""
        if max_items <= 0:
            return []
        n = self.count(tab_id)
        if n <= max_items:
            return []
        rows = self.conn.execute(
            """SELECT id, img_path, thumb_path FROM items
               WHERE tab_id=? AND starred=0
               ORDER BY sort_key ASC LIMIT ?""",
            (tab_id, n - max_items),
        ).fetchall()
        if not rows:
            return []
        ids = [r["id"] for r in rows]
        marks = ",".join("?" * len(ids))
        self.conn.execute(f"DELETE FROM items WHERE id IN ({marks})", ids)
        self.conn.commit()
        return _collect_paths(rows)

    def move_item(self, item_id: int, delta: int, newest_first: bool = True) -> None:
        """在列表里上/下移一位：交换两条的 sort_key。

        必须用 sort_key 而不是 created。created 是整秒，同一秒写入的多条
        完全相等，`WHERE created > ?` 找不到「相邻那条」，按了毫无反应
        （迁移进来的数据大批同秒，整组都动不了）。
        """
        item = self.get_item(item_id)
        if not item:
            return
        if newest_first:
            # 界面按 sort_key DESC 排（新的在上）：上移 = 找 sort_key 更大的那条
            op, order = (">", "ASC") if delta < 0 else ("<", "DESC")
        else:
            # 界面按 ASC 排（旧的在上），方向相反
            op, order = ("<", "DESC") if delta < 0 else (">", "ASC")
        row = self.conn.execute(
            f"""SELECT id, sort_key FROM items
                WHERE tab_id=? AND sort_key {op} ?
                ORDER BY sort_key {order} LIMIT 1""",
            (item.tab_id, item.sort_key),
        ).fetchone()
        if not row:
            return
        self.conn.execute(
            "UPDATE items SET sort_key=? WHERE id=?", (row["sort_key"], item_id)
        )
        self.conn.execute(
            "UPDATE items SET sort_key=? WHERE id=?", (item.sort_key, row["id"])
        )
        self.conn.commit()

    def stats(self) -> dict[str, Any]:
        total = self.count()
        images = int(
            self.conn.execute("SELECT COUNT(*) FROM items WHERE kind=2").fetchone()[0]
        )
        size = self.conn.execute(
            "SELECT COALESCE(SUM(img_bytes),0) FROM items WHERE kind=2"
        ).fetchone()[0]
        return {"total": total, "images": images, "img_bytes": size}

    def vacuum(self) -> None:
        self.conn.execute("VACUUM")
        self.conn.commit()

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass


def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# 「14:」这种只写小时的写法：按整点区间搜（用户常只记得大概几点，不记得几分）
_HOUR_ONLY_RE = re.compile(r"(\d{1,2})\s*[:：]")
# 时段区间：12:-16（= 12:00 到 16:59），也认 12:30-16:45 这种带分钟的
_HOUR_RANGE_RE = re.compile(r"(\d{1,2})[:：](\d{0,2})-(?:\s*)(\d{1,2})[:：]?(\d{0,2})")
# 日期区间：11-09=11-11（含两头整天）；等号分隔，跟时段区间的减号分开
_DATE_RANGE_RE = re.compile(r"(\d{1,2})-(\d{1,2})=(\d{1,2})-(\d{1,2})")


def _looks_like_time(kw: str) -> bool:
    """关键词看起来像日期/时间吗？

    只有像才去比创建时间。否则搜个「11」之类的普通数字，会把那天所有
    记录都捞出来——那就不叫搜时间了，叫噪声。
    认得：2026-11-11 / 2026/11/11 / 11-11 / 14:31 / 14:31:55 /
    2026年11月11日
    """
    if not any(ch.isdigit() for ch in kw):
        return False
    return bool(re.search(r"\d[-/:：年月日]\d", kw))


def _time_cond(kw: str, pat: str) -> tuple[str, list[Any]]:
    """时间类关键词的额外匹配条件（拼在标题/正文/来源那段 OR 后面）。

    「14:」这种只给小时、不给分钟的写法，按整点区间匹配（14:00–14:59），
    不用费劲打具体分钟；「12:-16」是时段区间；「11-09=11-11」是日期区间；
    其他像日期时间的写法照旧做字符串包含匹配。
    """
    m = _DATE_RANGE_RE.fullmatch(kw)
    if m:
        a = "%02d-%02d" % (int(m.group(1)), int(m.group(2)))
        b = "%02d-%02d" % (int(m.group(3)), int(m.group(4)))
        md = "strftime('%m-%d', created, 'unixepoch', 'localtime')"
        if a <= b:
            return (f" OR ({md} BETWEEN ? AND ?)", [a, b])
        # 跨年区间（12-25=01-05）：月-日字典序会绕回去，两头都算
        return (f" OR ({md} >= ? OR {md} <= ?)", [a, b])

    m = _HOUR_RANGE_RE.fullmatch(kw)
    if m:
        h1, mi1 = int(m.group(1)), int(m.group(2) or 0)
        h2, mi2 = int(m.group(3)), int(m.group(4) or 0)
        if h1 > 23 or h2 > 23 or mi1 > 59 or mi2 > 59:
            return "", []
        start = h1 * 10000 + mi1 * 100
        # 没写分钟就是「整点那一段」：12:-16 收 16:59:59 为止
        end = h2 * 10000 + mi2 * 100 + 59 if m.group(4) else h2 * 10000 + 5959
        sec = ("CAST(strftime('%H%M%S', created, 'unixepoch', 'localtime')"
               " AS INTEGER)")
        if start <= end:
            return (f" OR {sec} BETWEEN ? AND ?", [start, end])
        # 跨零点区间（23:-1）：两头都算
        return (f" OR ({sec} BETWEEN ? AND 235959 OR {sec} BETWEEN 0 AND ?)",
                [start, end])

    m = _HOUR_ONLY_RE.fullmatch(kw)
    if m:
        return (
            " OR CAST(strftime('%H', created, 'unixepoch', 'localtime')"
            " AS INTEGER)=?",
            [int(m.group(1))],
        )
    if _looks_like_time(kw):
        return (
            " OR strftime('%Y-%m-%d %H:%M:%S', created, 'unixepoch',"
            " 'localtime') LIKE ? ESCAPE '\\'",
            [pat],
        )
    return "", []


def remove_time_tokens(text: str) -> str:
    """把搜索文字里的日期/时间类词摘掉，只留普通关键词。

    时间筛选窗每次重新拼条件前用它清场，不然连点两次会叠出两组时间条件
    （两组是「同时满足」，结果直接空掉）。
    """
    keep = [
        kw for kw in text.split()
        if not (_DATE_RANGE_RE.fullmatch(kw) or _HOUR_RANGE_RE.fullmatch(kw)
                or _HOUR_ONLY_RE.fullmatch(kw) or _looks_like_time(kw))
    ]
    return " ".join(keep)


def _md5(text: str) -> str:
    """内容指纹，与 storage.text_hash 保持一致（去重要跨模块比对）。"""
    return hashlib.md5(text.encode("utf-8", "ignore")).hexdigest()


def _collect_paths(rows) -> list[str]:
    """把查询结果里的 img_path / thumb_path 摊平成待删文件清单。"""
    out: list[str] = []
    for r in rows:
        for p in (r["img_path"], r["thumb_path"]):
            if p:
                out.append(p)
    return out
