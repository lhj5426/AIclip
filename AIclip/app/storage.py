"""图片落盘、缩略图缓存、去重哈希。

策略
----
* 原图存 PNG（无损，截图多为 UI 界面，PNG 比 JPEG 小且清晰）。
* 缩略图固定长边 400px 存 JPEG，一份缓存服务所有显示尺寸，
  列表滚动时只做缩放不做解码。
* 数据库里存**相对路径**，整个 ClipDesk 文件夹可以随便搬家。
"""
from __future__ import annotations

import hashlib
import io
import os
import time
from pathlib import Path

from PIL import Image

from .config import DATA_DIR, IMAGES_DIR, THUMBS_DIR

THUMB_MAX_SIDE = 400
THUMB_QUALITY = 86


def _month_dir() -> Path:
    d = IMAGES_DIR / time.strftime("%Y%m")
    d.mkdir(parents=True, exist_ok=True)
    return d


def rel(p: Path) -> str:
    """转成相对 DATA_DIR 的路径字符串（统一用 /）。"""
    try:
        return p.resolve().relative_to(DATA_DIR.resolve()).as_posix()
    except Exception:
        return p.as_posix()


def abs_path(relpath: str) -> Path:
    if not relpath:
        return Path()
    p = Path(relpath)
    return p if p.is_absolute() else (DATA_DIR / p)


def save_jpg(jpg_bytes: bytes, ts: float | None = None) -> tuple[str, int, int, int]:
    """保存原图，返回 (相对路径, 宽, 高, 字节数)。

    文件名用本地时间的「年_月_日_时_分_秒_毫秒」：
    2026_11_01_12_26_42_123.jpg

    存 JPEG 不存 PNG：1920×1080 的截图 PNG 编码要 170ms 左右，
    光这一项就让人觉得「截图后过了半秒才响」；JPEG 快得多，文件也小。
    """
    now = time.time() if ts is None else float(ts)
    stamp = time.strftime("%Y_%m_%d_%H_%M_%S", time.localtime(now))
    ms = int(round((now - int(now)) * 1000)) % 1000
    dst = _month_dir() / f"{stamp}_{ms:03d}.jpg"
    if not dst.exists():
        dst.write_bytes(jpg_bytes)
    try:
        with Image.open(io.BytesIO(jpg_bytes)) as im:
            w, hgt = im.size
    except Exception:
        w, hgt = 0, 0
    return rel(dst), w, hgt, len(jpg_bytes)


def save_pil_image(im: Image.Image, ts: int | None = None) -> tuple[str, int, int, int]:
    buf = io.BytesIO()
    im.convert("RGB").save(buf, "JPEG", quality=92)
    return save_jpg(buf.getvalue(), ts)


def make_thumb(src_rel: str) -> str:
    """生成缩略图，返回相对路径。已存在则直接复用。"""
    src = abs_path(src_rel)
    if not src.exists():
        return ""
    dst = THUMBS_DIR / (src.stem + ".jpg")
    if dst.exists() and dst.stat().st_mtime >= src.stat().st_mtime:
        return rel(dst)
    try:
        with Image.open(src) as im:
            im = im.convert("RGB")
            im.thumbnail((THUMB_MAX_SIDE, THUMB_MAX_SIDE), Image.LANCZOS)
            tmp = dst.with_suffix(".tmp")
            im.save(tmp, "JPEG", quality=THUMB_QUALITY, optimize=True)
            os.replace(tmp, dst)
        return rel(dst)
    except Exception:
        return ""


def remove_files(paths: list[str]) -> None:
    for p in paths:
        if not p:
            continue
        try:
            fp = abs_path(p)
            if fp.exists():
                fp.unlink()
        except Exception:
            pass


def text_hash(text: str) -> str:
    return hashlib.md5(text.encode("utf-8", "ignore")).hexdigest()


def bytes_hash(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def human_size(n: int) -> str:
    f = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if f < 1024 or unit == "GB":
            return f"{f:.0f} {unit}" if unit == "B" else f"{f:.1f} {unit}"
        f /= 1024
    return f"{f:.1f} GB"
