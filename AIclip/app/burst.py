"""大爆炸（Big Bang）：把一段文字炸成一个个词块。

分词用 jieba（纯 Python，离线，词典内置）。没装 jieba 时退化成
「按标点/空白切句」，保证功能不会整个崩掉。

繁体的坑：jieba 的词典是简体，`墮落/聖/女們` 会切得很碎。所以先转成
简体分词，再把词边界映射回原文（繁简绝大多数是 1:1 字符，长度一致时
映射是安全的），切出来的词块既准确又是原文的繁体字。
"""
from __future__ import annotations

import logging
import re

from .zhconv import to_simplified

MAX_CHARS = 3000          # 跟锤子一致：一次最多炸 3000 字

# 没 jieba 时的退化切分：标点保留成单独的块，其余按空白切
_PUNCT = "，。、；：？！“”‘’（）《》〈〉【】—…·,.!?;:\"'()[]{}<>~`｜|"
_FALLBACK_RE = re.compile(r"(\s+|[" + re.escape(_PUNCT) + r"])")

_jieba = None
_jieba_failed = False


def _get_jieba():
    global _jieba, _jieba_failed
    if _jieba is not None or _jieba_failed:
        return _jieba
    try:
        # jieba 一 import 就 import pkg_resources，会往控制台丢一条
        # DeprecationWarning，用户看着像报错，这里吃掉
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            import jieba
        jieba.setLogLevel(logging.WARNING)
        _jieba = jieba
    except Exception:
        logging.exception("jieba 不可用，退化成按标点切句")
        _jieba_failed = True
        _jieba = None
    return _jieba


def warmup() -> None:
    """提前加载词典（首次约 3 秒）。放后台线程调，别卡住界面。"""
    j = _get_jieba()
    if j is not None:
        j.initialize()
        list(j.cut("预热"))


def _cut(text: str) -> list[str]:
    j = _get_jieba()
    if j is None:
        # 退化：空白和标点各自成块，剩下的连续片段成一块
        tokens: list[str] = []
        for part in _FALLBACK_RE.split(text):
            if not part:
                continue
            tokens.append(part)
        return tokens
    return [t for t in j.cut(text) if t]


def split_words(text: str) -> list[str]:
    """把文本切成词块。标点、空白、换行都会单独成块（界面上也要显示）。"""
    if not text or not text.strip():
        return []
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS]

    simp = to_simplified(text)
    if simp != text and len(simp) == len(text):
        # 繁体：按简体切词，再按同样长度在原串上切片，保住原文用字
        tokens: list[str] = []
        pos = 0
        for t in _cut(simp):
            n = len(t)
            tokens.append(text[pos:pos + n])
            pos += n
        if pos == len(text):
            return tokens
    return _cut(text)
