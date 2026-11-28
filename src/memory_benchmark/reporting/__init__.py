"""MemBridge 实验报告模块：独立原生报告与 6 类能力融合聚合。"""

from memory_benchmark.reporting.fusion import aggregate_suite_runs
from memory_benchmark.reporting.native import build_native_report

__all__ = ["aggregate_suite_runs", "build_native_report"]
