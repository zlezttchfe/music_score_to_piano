"""OMR 引擎抽象接口。

约定：所有引擎接收一组图片路径（按顺序为同一首乐曲的多页），
输出一个 MusicXML 文件路径。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path


class OmrEngine(ABC):
    """OMR 引擎抽象基类。"""

    name: str = "base"

    @abstractmethod
    def transcribe(self, image_paths: list[Path], out_dir: Path) -> Path:
        """将图片识别为 MusicXML。

        Args:
            image_paths: 输入图片路径列表（按页顺序）。
            out_dir:     输出目录，已存在。

        Returns:
            生成的 .musicxml 文件路径。

        Raises:
            RuntimeError: 引擎执行失败或未生成有效输出。
        """
        raise NotImplementedError


class OmrError(RuntimeError):
    """OMR 引擎执行异常。"""
