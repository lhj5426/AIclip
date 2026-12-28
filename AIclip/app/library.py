"""多库管理：每个标签对应一个独立的 SQLite 文件。

旧版 Clipdiary 的模型是「一个片段库一个 .sdb 文件」，这里照搬：
历史库自动捕获剪贴板，片段库由用户新建。这样单个库能单独备份、
单独拷给别人，删一个库也不会误伤其他库。

代价是跨库搜索要自己遍历合并 —— 见 query_all()。
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from .config import DATA_DIR
from .db import Database, Item

DBS_DIR = DATA_DIR / "dbs"
ORDER_FILE = DBS_DIR / "_order.json"
HISTORY = "历史"                 # 剪贴板历史库，固定存在、不可删
LEGACY_DB = DATA_DIR / "clipdesk.db"

_BAD_CHARS = '\\/:*?"<>|'


def safe_name(name: str) -> str:
    """库名要能直接当文件名用，去掉 Windows 不允许的字符。"""
    out = "".join("_" if ch in _BAD_CHARS else ch for ch in (name or "")).strip()
    out = out.strip(". ")
    return out[:40] or "库"


class Library:
    """一组独立的数据库，界面上的标签就是它们。"""

    def __init__(self, cfg):
        self.cfg = cfg
        DBS_DIR.mkdir(parents=True, exist_ok=True)
        self._dbs: dict[str, Database] = {}
        self._order: list[str] = []
        self._migrate_legacy()
        self._load()
        self._current = self._order[0] if self._order else HISTORY

    # ------------------------------------------------------------ 打开/关闭
    def _open(self, name: str) -> Database:
        db = self._dbs.get(name)
        if db is None:
            db = Database(DBS_DIR / f"{safe_name(name)}.db")
            self._dbs[name] = db
        return db

    def _load(self) -> None:
        try:
            raw = json.loads(ORDER_FILE.read_text("utf-8"))
            self._order = [str(x) for x in raw if str(x).strip()]
        except Exception:
            self._order = []

        disk = {p.stem for p in DBS_DIR.glob("*.db")}
        # 顺序表里已经不存在于磁盘上的，剔掉
        self._order = [n for n in self._order if n in disk]
        # 磁盘上有但顺序表里没有的，补到末尾
        for n in sorted(disk - set(self._order)):
            self._order.append(n)

        if not self._order:
            self._order = [HISTORY]
        # 历史库永远排第一
        if HISTORY in self._order:
            self._order.remove(HISTORY)
        self._order.insert(0, HISTORY)

        for n in self._order:
            self._open(n)
        self._save_order()

    def _save_order(self) -> None:
        try:
            ORDER_FILE.write_text(
                json.dumps(self._order, ensure_ascii=False, indent=2), "utf-8")
        except OSError:
            logging.exception("写入库顺序失败")

    # ------------------------------------------------------------ 迁移
    def _migrate_legacy(self) -> None:
        """把老的单库（items.tab_id 分区）拆成每个标签一个文件。

        只在 dbs 目录里还没有任何 .db 时跑一次，老库改名留档，不删。
        """
        if any(DBS_DIR.glob("*.db")):
            return
        if not LEGACY_DB.exists():
            Database(DBS_DIR / f"{HISTORY}.db").close()
            return

        try:
            legacy = Database(LEGACY_DB)
        except Exception:
            logging.exception("老库打不开，跳过迁移")
            return

        try:
            tabs = legacy.tabs()
            total = legacy.count()
            if not tabs or total == 0:
                legacy.close()
                Database(DBS_DIR / f"{HISTORY}.db").close()
                return

            logging.info("开始迁移老库：%d 个标签，%d 条", len(tabs), total)
            for t in tabs:
                name = safe_name(t["name"])
                db = Database(DBS_DIR / f"{name}.db")
                rows = legacy.query(tab_id=int(t["id"]), limit=1_000_000)
                for it in rows:
                    it.id = 0
                    it.tab_id = 1
                    db.add_item(it)
                logging.info("  [%s] -> %s.db  %d 条", t["name"], name, len(rows))
                db.close()
            legacy.close()
            # 留档：改名而不是删除，出问题还能翻回来
            target = LEGACY_DB.with_name(LEGACY_DB.name + ".migrated")
            if target.exists():
                target.unlink()
            LEGACY_DB.rename(target)
            logging.info("老库已改名为 %s", target.name)
        except Exception:
            logging.exception("迁移失败，保留原库不动")

    # ------------------------------------------------------------ 基本属性
    @property
    def names(self) -> list[str]:
        return list(self._order)

    @property
    def current_name(self) -> str:
        return self._current

    @property
    def db(self) -> Database:
        return self._open(self._current)

    @property
    def history(self) -> Database:
        return self._open(HISTORY)

    def db_of(self, name: str) -> Database:
        return self._open(name)

    def index_of(self, name: str) -> int:
        try:
            return self._order.index(name)
        except ValueError:
            return -1

    def select(self, index: int) -> str:
        if 0 <= index < len(self._order):
            self._current = self._order[index]
        return self._current

    def select_name(self, name: str) -> str:
        if name in self._order:
            self._current = name
        return self._current

    # ------------------------------------------------------------ 增删改
    def create(self, name: str) -> str:
        name = safe_name(name)
        if not name:
            raise ValueError("名称不能为空")
        if name in self._order:
            raise ValueError(f"「{name}」已经存在")
        self._open(name)
        self._order.append(name)
        self._save_order()
        return name

    def rename(self, old: str, new: str) -> str:
        new = safe_name(new)
        if old not in self._order:
            raise ValueError("找不到这个库")
        if new == old:
            return new
        if new in self._order:
            raise ValueError(f"「{new}」已经存在")

        old_path = DBS_DIR / f"{safe_name(old)}.db"
        new_path = DBS_DIR / f"{new}.db"
        db = self._dbs.pop(old, None)
        if db is not None:
            db.close()
        if new_path.exists():
            raise ValueError(f"文件 {new_path.name} 已存在")
        old_path.rename(new_path)

        self._order[self._order.index(old)] = new
        if self._current == old:
            self._current = new
        self._save_order()
        return new

    def remove(self, name: str) -> list[str]:
        """删除一个库，返回需要清理的图片路径。

        历史库不允许删 —— 它是剪贴板自动捕获的落点，删了程序就没地方存了。
        """
        if name == HISTORY:
            raise ValueError("历史库不能删除")
        if name not in self._order:
            raise ValueError("找不到这个库")

        db = self._dbs.pop(name, None)
        paths: list[str] = []
        if db is not None:
            paths = [p for it in db.query(limit=1_000_000)
                     for p in (it.img_path, it.thumb_path) if p]
            db.close()
        path = DBS_DIR / f"{safe_name(name)}.db"
        try:
            path.unlink()
        except OSError:
            logging.exception("删除库文件失败: %s", path)

        idx = self._order.index(name)
        self._order.remove(name)
        if self._current == name:
            self._current = self._order[max(0, min(idx, len(self._order) - 1))]
        self._save_order()
        return paths

    def move(self, name: str, delta: int) -> None:
        if name not in self._order or name == HISTORY:
            return
        idx = self._order.index(name)
        new_idx = idx + delta
        # 不能移到历史库前面
        if not (1 <= new_idx < len(self._order)):
            return
        self._order[idx], self._order[new_idx] = self._order[new_idx], self._order[idx]
        self._save_order()

    # ------------------------------------------------------------ 跨库
    def query_all(self, **kw) -> list[Item]:
        """遍历所有库查询，合并后按时间倒序。

        每条 Item 打上 db_file（库名），后续的删除/标记用过要靠它找对库。
        """
        kw.pop("tab_id", None)
        out: list[Item] = []
        for name in self._order:
            try:
                rows = self.db_of(name).query(**kw)
            except Exception:
                logging.exception("查询库 %s 失败", name)
                continue
            for it in rows:
                it.db_file = name
                out.append(it)
        out.sort(key=lambda x: x.sort_key, reverse=bool(kw.get("order_newest", True)))
        return out

    def count_all(self, **kw) -> int:
        kw.pop("tab_id", None)
        n = 0
        for name in self._order:
            try:
                n += self.db_of(name).count_filtered(**kw)
            except Exception:
                logging.exception("统计库 %s 失败", name)
        return n

    def images_in_use(self) -> set[str]:
        """所有库里还在引用的图片路径，删文件前用来判断有没有别人在用。"""
        used: set[str] = set()
        for name in self._order:
            try:
                for r in self.db_of(name).conn.execute(
                        "SELECT img_path, thumb_path FROM items"):
                    if r[0]:
                        used.add(r[0])
                    if r[1]:
                        used.add(r[1])
            except Exception:
                logging.exception("扫描库 %s 的图片失败", name)
        return used

    def close_all(self) -> None:
        for db in self._dbs.values():
            try:
                db.close()
            except Exception:
                pass
        self._dbs.clear()
