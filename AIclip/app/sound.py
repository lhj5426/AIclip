"""复制提示音。

wav 走 winsound（Windows 原生 PlaySound，每次播放重新开设备，
不会像 QSoundEffect 那样放久了音频端点被回收后永久哑掉）；
mp3/flac 之类退回 QMediaPlayer，因为 winsound 只吃未压缩格式。

两个对象都延迟到第一次播放才创建：没开提示音的人不该在启动时
白加载一遍音频后端。QtMultimedia 也只在播放时才 import。
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

from PySide6.QtCore import QObject, QUrl

from .config import Config

# 默认音效：Windows 自带的通知声。都没有就静音，不报错
_CANDIDATES = (
    r"C:\Windows\Media\notify.wav",
    r"C:\Windows\Media\Windows Notify.wav",
    r"C:\Windows\Media\ding.wav",
)

VOLUME = 0.9


def default_sound() -> str:
    for p in _CANDIDATES:
        if Path(p).is_file():
            return p
    return ""


def list_system_sounds() -> list[str]:
    """Windows 自带音效，给设置里的下拉框用。"""
    d = Path(r"C:\Windows\Media")
    if not d.is_dir():
        return []
    try:
        return sorted(
            (str(p) for p in d.glob("*.wav")),
            key=lambda s: Path(s).stem.lower(),
        )
    except OSError:
        return []


def _same(a: str, b: str) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


class SoundPlayer(QObject):
    def __init__(self, cfg: Config, parent=None):
        super().__init__(parent)
        self.cfg = cfg
        self._effect = None      # QSoundEffect，只用于 wav
        self._player = None      # QMediaPlayer，其他格式
        self._out = None

    def current_path(self) -> str:
        p = str(self.cfg["sound_file"] or "").strip()
        return p or default_sound()

    def play(self, path: str = "", force: bool = False) -> bool:
        """播放提示音。返回是否真的发出去了。

        force=True 用于设置里的「试听」：没勾选也要能听。
        """
        if not force and not self.cfg["sound_enabled"]:
            return False
        target = path or self.current_path()
        if not target or not Path(target).is_file():
            return False
        try:
            if target.lower().endswith(".wav"):
                self._play_effect(target)
            else:
                self._play_media(target)
            return True
        except Exception:
            # 音频后端缺失、文件损坏、设备被独占，都不该影响复制本身
            logging.exception("播放提示音失败: %s", target)
            return False

    def _play_effect(self, path: str) -> None:
        # 不用 QSoundEffect：它常驻一个 WASAPI 音频流，Windows 端点被回收后
        # 会永久哑掉（QTBUG-129593 系列），表现就是「一开始响、过一会儿就不响」。
        # winsound 每次播放重新开设备，不存在这个问题。
        import winsound
        winsound.PlaySound(
            path, winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)

    def _play_media(self, path: str) -> None:
        from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer

        if self._player is None:
            self._out = QAudioOutput(self)
            self._out.setVolume(VOLUME)
            self._player = QMediaPlayer(self)
            self._player.setAudioOutput(self._out)
        self._player.stop()
        self._player.setSource(QUrl.fromLocalFile(path))
        self._player.play()
