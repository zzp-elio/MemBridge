"""MemBridge: Standardized C/S evaluation middleware for AI Agent long-term memory systems.

核心边界：领域实体与协议在 `core/`，基准适配在 `benchmark_adapters/`，
执行编排在 `runners/`，报告统计在 `reporting/`，CLI 入口在 `__main__.py`。
"""

from __future__ import annotations

from importlib import metadata
from pathlib import Path
import tomllib


def _resolve_version() -> str:
    try:
        return metadata.version("membridge")
    except metadata.PackageNotFoundError:
        pyproject_path = Path(__file__).resolve().parents[2] / "pyproject.toml"
        if pyproject_path.is_file():
            data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
            return str(data.get("project", {}).get("version", "0.2.0"))
        return "0.2.0"


__all__ = ["__version__"]

__version__ = _resolve_version()
