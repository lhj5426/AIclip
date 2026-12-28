"""繁体转简体。

走 Windows 自带的 NLS 映射（LCMapStringEx + LCMAP_SIMPLIFIED_CHINESE），
不装任何第三方库、不联网。OpenCC 的转换质量更好，但要带几十 MB 词典，
这里只是「看标题不顺眼、转一下」的用途，系统内置的够用。
"""
from __future__ import annotations

import ctypes

_LCMAP_SIMPLIFIED_CHINESE = 0x02000000
_LOCALE = "zh-Hans"

_k32 = None


def _kernel32():
    global _k32
    if _k32 is None:
        _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    return _k32


def to_simplified(text: str) -> str:
    """繁体转简体。转换失败原样返回，绝不让调用方拿到空串。"""
    if not text or not text.strip():
        return text
    try:
        k32 = _kernel32()
        # 目标缓冲按 2 倍留余量：少数字符映射后长度可能变化
        buf = ctypes.create_unicode_buffer(len(text) * 2 + 8)
        n = k32.LCMapStringEx(
            _LOCALE, _LCMAP_SIMPLIFIED_CHINESE,
            text, len(text), buf, len(buf), None, None, 0,
        )
        if n <= 0:
            return text
        return buf.value
    except Exception:
        return text
