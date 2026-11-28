"""打包随附的极小固定冒烟测试资源路径辅助。"""

from __future__ import annotations

from pathlib import Path


def smoke_fixtures_root() -> Path:
    """返回随代码/安装一同分发的 5 基准固定冒烟原始数据根目录。"""
    return Path(__file__).resolve().parent / "smoke"


__all__ = ["smoke_fixtures_root"]
