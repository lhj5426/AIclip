"""识别文本是不是颜色代码（参考 KwikPaste 的颜色识别）。

列表里遇到颜色代码时直接画一个色块，一眼看出是什么颜色。
支持：
- Hex：`#RGB` / `#RGBA` / `#RRGGBB` / `#RRGGBBAA`（大小写都行）
- 裸 RGB：`240,116,39` 或 `240, 116, 39`（每项 0~255）
- 颜色函数：`rgb(...)` / `rgba(...)` / `hsl(...)` / `hsla(...)` / `hsv(...)` /
  `hsva(...)` / `hwb(...)` 等 Qt 能解析的写法
纯英文单词（如 red、blue）不当颜色，避免把普通单词误判。
"""
from __future__ import annotations

import re

from PySide6.QtGui import QColor

_HEX_RE = re.compile(r"^#([0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_FN_RE = re.compile(
    r"^(rgba?|hsla?|hsva?|hwb|lab|lch|oklab|oklch|color)\(.+\)$", re.IGNORECASE)
# 裸 RGB 写法：240,116,39（取色器/设计工具常这样给）
_BARE_RGB_RE = re.compile(r"^\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}$")


def color_of_text(text: str) -> QColor | None:
    """文本整体就是一个颜色代码时返回对应 QColor，否则 None。"""
    v = (text or "").strip()
    if not v or len(v) > 120:
        return None

    m = _HEX_RE.match(v)
    if m:
        h = m.group(1)
        if len(h) == 3:
            r, g, b = (int(c * 2, 16) for c in h)
            return QColor(r, g, b)
        if len(h) == 4:
            r, g, b, a = (int(c * 2, 16) for c in h)
            return QColor(r, g, b, a)
        if len(h) == 6:
            return QColor("#" + h)
        # 8 位按 CSS 的 RRGGBBAA 解释
        r = int(h[0:2], 16)
        g = int(h[2:4], 16)
        b = int(h[4:6], 16)
        a = int(h[6:8], 16)
        return QColor(r, g, b, a)

    if _BARE_RGB_RE.match(v):
        r, g, b = (int(x) for x in v.split(","))
        if r <= 255 and g <= 255 and b <= 255:
            return QColor(r, g, b)
        return None

    if _FN_RE.match(v) and not any(ch in v for ch in ";<>"):
        c = _parse_fn_color(v)
        if c is not None:
            return c
        c = QColor.fromString(v)
        if c.isValid():
            return c
    return None


def _split_args(body: str) -> list[str] | None:
    """把函数括号里的参数拆开：同时支持逗号语法和空格/斜杠语法。"""
    body = body.replace("/", " ").replace(",", " ").strip()
    parts = [p for p in body.split() if p]
    if not (3 <= len(parts) <= 4):
        return None
    return parts


def _num(tok: str, scale: float = 255.0) -> float | None:
    tok = tok.strip().lower()
    if tok.endswith("%"):
        try:
            return float(tok[:-1]) / 100.0 * scale
        except ValueError:
            return None
    if tok.endswith("deg"):
        tok = tok[:-3]
    try:
        return float(tok)
    except ValueError:
        return None


def _alpha(tok: str) -> int:
    f = _num(tok, 1.0)
    if f is None:
        return 255
    return max(0, min(255, int(round(f * 255))))


def _parse_fn_color(v: str) -> QColor | None:
    """自己解析 rgb()/rgba()/hsl()/hsla()（Qt 的 fromString 不吃这些 CSS 语法）。"""
    m = re.match(r"^([a-zA-Z]+)\((.+)\)$", v)
    if not m:
        return None
    fn = m.group(1).lower()
    args = _split_args(m.group(2))
    if args is None:
        return None
    if fn in ("rgb", "rgba"):
        vals = [_num(a, 255.0) for a in args[:3]]
        if any(x is None for x in vals):
            return None
        r, g, b = (max(0, min(255, int(round(x)))) for x in vals)
        a = _alpha(args[3]) if len(args) == 4 else 255
        return QColor(r, g, b, a)
    if fn in ("hsl", "hsla"):
        h = _num(args[0], 1.0)
        sat = _num(args[1], 1.0)
        li = _num(args[2], 1.0)
        if h is None or sat is None or li is None:
            return None
        # 这里的百分比已被 _num(scale=1) 换算成 0~1
        sat = max(0.0, min(1.0, sat))
        li = max(0.0, min(1.0, li))
        c = QColor()
        c.setHslF((h % 360) / 360.0, sat, li)
        if len(args) == 4:
            c.setAlpha(_alpha(args[3]))
        return c
    return None


def is_color_text(text: str) -> bool:
    return color_of_text(text) is not None
