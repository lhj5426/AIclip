"""把「选好的日期/时段」拼成搜索框认的时间条件。

单独放一个不 import Qt 的小模块：界面那边只管把控件上的值转成字符串，
拼写法和顺序校验都在这里，能脱离界面直接测。
"""
from __future__ import annotations


def _md(date_text: str) -> str:
    """'2026-11-09' -> '11-09'。日期写法固定是 yyyy-MM-dd。"""
    y, m, d = date_text.split("-")
    return "%02d-%02d" % (int(m), int(d))


def make_cond(date_from: str = "", date_to: str = "",
              time_from: str = "", time_to: str = "") -> str:
    """拼出时间条件，例如 '11-09=11-11 09:30-18:00'。

    日期 '2026-11-09'，时间 '09:30'；留空表示不限。两头填反了自动对调。
    """
    parts: list[str] = []
    if date_from and date_to:
        a, b = _md(date_from), _md(date_to)
        if a > b:
            a, b = b, a
        parts.append(f"{a}={b}")
    if time_from and time_to:
        a, b = time_from, time_to
        if a > b:
            a, b = b, a
        parts.append(f"{a}-{b}")
    return " ".join(parts)
