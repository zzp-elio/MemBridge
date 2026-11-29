"""运行期日志与终端实时进度工具。

本模块负责：
1. 将单次评测运行的脱敏文本日志写入 `logs/run.log`、结构化事件写入 `logs/events.jsonl`；
2. 对 URL 凭据、认证头、API Key 及可能包含正文/记忆/Prompt 的字段做边界脱敏；
3. 基于 Rich `Progress` 在 `stderr` 提供 TTY 动态刷新进度条，并在非 TTY / 重定向 / CI 环境自动降级为节流纯文本，严禁向 `stdout` 输出任何控制字符或干扰最终 JSON 输出。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit

from rich.console import Console
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TaskID,
    TextColumn,
    TimeElapsedColumn,
)

_URL_RE = re.compile(r"https?://[^\s'\"<>]+")
_AUTH_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+")
_KEY_TOKEN_RE = re.compile(r"\b(?:sk|rk|pk)-[A-Za-z0-9_-]{8,}\b")
_SECRET_KV_RE = re.compile(
    r"""(?i)(\b(?:api[_-]?key|api[_-]?token|authorization|auth[_-]?token|access[_-]?token|memory[_-]?server[_-]?token|password|secret|token)\b["']?\s*[:=]\s*)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;}\]]+)"""
)
_SECRET_ENV_NAMES = ("API_KEY", "OPENAI_API_KEY", "MEMORY_SERVER_TOKEN")

_REDACTED_FIELD_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "api_token",
        "access_token",
        "authorization",
        "auth",
        "password",
        "passwd",
        "secret",
        "secret_key",
        "formatted_memory",
        "memory",
        "memories",
        "memory_context",
        "answer",
        "predicted_answer",
        "gold_answer",
        "answer_prompt",
        "prompt",
        "prompts",
        "question",
        "question_text",
        "content",
        "messages",
        "request_body",
        "response_body",
        "body",
        "turns",
        "raw_response",
    }
)
_URL_FIELD_KEYS = frozenset({"url", "server_url", "base_url", "endpoint_url"})


def detect_interactive_stderr() -> bool:
    """判断当前 stderr 是否适合渲染 Rich 动态进度条。"""
    if os.environ.get("NO_COLOR") is not None:
        return False
    if os.environ.get("CI", "").strip().lower() in {"1", "true", "yes"}:
        return False
    if os.environ.get("TERM", "").strip().lower() == "dumb":
        return False
    isatty = getattr(sys.stderr, "isatty", None)
    return bool(callable(isatty) and isatty())


def redact_url(raw_url: str | None) -> str:
    """剥离 URL 中的 userinfo 凭据、query 与 fragment，仅保留安全端点轮廓。"""
    if not raw_url or not str(raw_url).strip():
        return ""
    text = str(raw_url).strip()
    try:
        parsed = urlsplit(text)
        if not parsed.scheme or not parsed.netloc:
            return "<invalid-url>"
        hostname = parsed.hostname or ""
        if not hostname:
            return "<invalid-url>"
        if ":" in hostname and not hostname.startswith("["):
            hostname = f"[{hostname}]"
        port = parsed.port
        port_suffix = f":{port}" if port is not None else ""
        return urlunsplit((parsed.scheme, f"{hostname}{port_suffix}", parsed.path, "", ""))
    except ValueError:
        return "<invalid-url>"


def sanitize_log_text(value: Any, *, max_len: int = 300) -> str:
    """将错误或日志字符串做单行化、密钥脱敏与长度截断。"""
    if value is None:
        return ""
    text = str(value).replace("\r", " ").replace("\n", " ")
    text = _URL_RE.sub(lambda m: redact_url(m.group(0)), text)
    # Remove configured opaque credentials even when a remote error echoes
    # them without a label. Ignore empty/very short values to avoid mangling logs.
    for name in _SECRET_ENV_NAMES:
        secret = os.environ.get(name, "").strip()
        if len(secret) >= 8:
            text = text.replace(secret, "***REDACTED***")
    text = _AUTH_RE.sub(r"\1 ***REDACTED***", text)
    text = _KEY_TOKEN_RE.sub("***REDACTED***", text)
    text = _SECRET_KV_RE.sub(r"\1***REDACTED***", text)
    text = " ".join(text.split())
    if max_len > 3 and len(text) > max_len:
        return text[: max_len - 3] + "..."
    return text


def sanitize_payload(value: Any, *, max_str_len: int = 300) -> Any:
    """递归对结构化事件载荷脱敏，阻断密钥、请求体、记忆与 Prompt 明文入日志。"""
    if isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            key_norm = key_str.strip().lower()
            if key_norm in _REDACTED_FIELD_KEYS:
                sanitized[key_str] = "<redacted>"
            elif key_norm in _URL_FIELD_KEYS and isinstance(v, str):
                sanitized[key_str] = redact_url(v)
            else:
                sanitized[key_str] = sanitize_payload(v, max_str_len=max_str_len)
        return sanitized
    if isinstance(value, list):
        return [sanitize_payload(item, max_str_len=max_str_len) for item in value]
    if isinstance(value, tuple):
        return [sanitize_payload(item, max_str_len=max_str_len) for item in value]
    if isinstance(value, str):
        return sanitize_log_text(value, max_len=max_str_len)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return sanitize_log_text(value, max_len=max_str_len)


def create_stderr_console(*, is_tty: bool | None = None) -> tuple[Console, bool]:
    """创建仅写向 stderr 的 Rich Console，非 TTY 时关闭颜色和 ANSI 序列。"""
    resolved_tty = detect_interactive_stderr() if is_tty is None else bool(is_tty)
    console = Console(
        stderr=True,
        force_terminal=resolved_tty,
        no_color=not resolved_tty,
        highlight=False,
        soft_wrap=True,
    )
    return console, resolved_tty


@dataclass
class _StageTrackState:
    description: str
    total: int
    completed: int = 0
    started_at: float = 0.0
    last_plain_emit_at: float = 0.0
    last_plain_completed: int = -1
    removed: bool = False


class ExperimentProgress:
    """面向终端运行的线程安全实时进度控制器（TTY 用 Rich，非 TTY 降级纯文本）。"""

    def __init__(
        self,
        *,
        console: Console | None = None,
        is_tty: bool | None = None,
        enabled: bool = True,
        plain_interval_seconds: float = 2.0,
    ) -> None:
        if console is None:
            self.console, self.is_tty = create_stderr_console(is_tty=is_tty)
        else:
            self.console = console
            self.is_tty = bool(console.is_terminal) if is_tty is None else bool(is_tty)
        self.enabled = bool(enabled)
        self.plain_interval_seconds = max(0.05, float(plain_interval_seconds))
        self._lock = threading.Lock()
        self._stages: dict[TaskID, _StageTrackState] = {}
        self._next_fallback_id = 0
        self._started = False
        self._progress: Progress | None = None
        if self.enabled and self.is_tty:
            self._progress = Progress(
                SpinnerColumn(),
                TextColumn("{task.description}"),
                BarColumn(bar_width=18),
                MofNCompleteColumn(),
                TextColumn("{task.percentage:>5.1f}%"),
                TimeElapsedColumn(),
                TextColumn("{task.fields[meta]}"),
                console=self.console,
                transient=False,
                refresh_per_second=4,
            )

    def __enter__(self) -> "ExperimentProgress":
        with self._lock:
            if self._progress is not None and not self._started:
                self._progress.start()
                self._started = True
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            if self._progress is not None and self._started:
                try:
                    self._progress.stop()
                finally:
                    self._started = False

    def print_line(self, message: str, *, style: str = "") -> None:
        """向 stderr 安全输出单行信息（不破坏活跃进度条、禁用 Rich markup 解析）。"""
        if not self.enabled:
            return
        safe_text = sanitize_log_text(message, max_len=1000)
        with self._lock:
            target_console = self._progress.console if (self._progress is not None and self._started) else self.console
            if self.is_tty and style:
                target_console.print(safe_text, style=style, markup=False)
            else:
                target_console.print(safe_text, markup=False)

    def begin_stage(
        self,
        description: str,
        *,
        total: int,
        meta: str = "",
        emit_plain_start: bool = True,
    ) -> TaskID:
        safe_desc = sanitize_log_text(description, max_len=120)
        safe_meta = sanitize_log_text(meta, max_len=120)
        resolved_total = max(0, int(total))
        now = time.monotonic()
        with self._lock:
            if self._progress is not None and self._started:
                task_id = self._progress.add_task(
                    safe_desc,
                    total=max(1, resolved_total) if resolved_total == 0 else resolved_total,
                    completed=0,
                    meta=safe_meta,
                )
                if resolved_total == 0:
                    self._progress.update(task_id, total=0, completed=0)
            else:
                self._next_fallback_id += 1
                task_id = TaskID(self._next_fallback_id)
            self._stages[task_id] = _StageTrackState(
                description=safe_desc,
                total=resolved_total,
                completed=0,
                started_at=now,
                last_plain_emit_at=now,
                last_plain_completed=0,
            )
            if self.enabled and not self.is_tty and emit_plain_start:
                suffix = f" | {safe_meta}" if safe_meta else ""
                self.console.print(
                    f"[progress] {safe_desc}: 0/{resolved_total} (0.0%){suffix}",
                    markup=False,
                )
            return task_id

    def update_stage(
        self,
        task_id: TaskID,
        *,
        completed: int | None = None,
        advance: int = 0,
        description: str | None = None,
        meta: str = "",
        force_plain: bool = False,
        logger: "RunLogger | None" = None,
    ) -> None:
        safe_meta = sanitize_log_text(meta, max_len=120)
        now = time.monotonic()
        plain_line: str | None = None
        with self._lock:
            state = self._stages.get(task_id)
            if state is None:
                return
            if description is not None:
                state.description = sanitize_log_text(description, max_len=120)
            if completed is not None:
                state.completed = max(0, int(completed))
            elif advance:
                state.completed = max(0, state.completed + int(advance))

            if self._progress is not None and self._started and not state.removed:
                kwargs: dict[str, Any] = {
                    "completed": state.completed,
                    "meta": safe_meta,
                }
                if description is not None:
                    kwargs["description"] = state.description
                self._progress.update(task_id, **kwargs)

            if self.enabled and not self.is_tty:
                step = max(1, (state.total + 3) // 4) if state.total > 0 else 1
                progressed = state.completed > state.last_plain_completed
                due_by_step = progressed and (state.completed - state.last_plain_completed >= step)
                due_by_time = progressed and (now - state.last_plain_emit_at >= self.plain_interval_seconds)
                if force_plain or due_by_step or due_by_time:
                    elapsed = max(0.0, now - state.started_at)
                    pct = (
                        100.0
                        if state.total == 0
                        else min(100.0, (state.completed / state.total) * 100.0)
                    )
                    suffix = f" | {safe_meta}" if safe_meta else ""
                    plain_line = (
                        f"[progress] {state.description}: {state.completed}/{state.total} "
                        f"({pct:.1f}%){suffix} | elapsed={elapsed:.1f}s"
                    )
                    self.console.print(plain_line, markup=False)
                    state.last_plain_emit_at = now
                    state.last_plain_completed = state.completed

        if logger is not None and plain_line is not None:
            logger.info(plain_line, to_console=False)

    def finish_stage(
        self,
        task_id: TaskID,
        *,
        status: str = "done",
        meta: str = "",
        remove: bool = False,
        logger: "RunLogger | None" = None,
    ) -> None:
        safe_meta = sanitize_log_text(meta, max_len=120)
        now = time.monotonic()
        plain_line: str | None = None
        with self._lock:
            state = self._stages.get(task_id)
            if state is None:
                return
            elapsed = max(0.0, now - state.started_at)
            pct = (
                100.0
                if state.total == 0
                else min(100.0, (state.completed / state.total) * 100.0)
            )
            combined_meta = f"{status}" + (f" | {safe_meta}" if safe_meta else "")
            if self._progress is not None and self._started and not state.removed:
                if remove:
                    self._progress.remove_task(task_id)
                    state.removed = True
                else:
                    self._progress.update(
                        task_id,
                        completed=state.completed,
                        meta=combined_meta,
                    )
                    self._progress.stop_task(task_id)

            if self.enabled and not self.is_tty:
                plain_line = (
                    f"[progress] {state.description}: {state.completed}/{state.total} "
                    f"({pct:.1f}%) | {combined_meta} | elapsed={elapsed:.1f}s"
                )
                self.console.print(plain_line, markup=False)
                state.last_plain_emit_at = now
                state.last_plain_completed = state.completed

        if logger is not None and plain_line is not None:
            logger.info(plain_line, to_console=False)


class RunLogger:
    """写入单次运行的 `run.log`、`events.jsonl` 与脱敏 `stderr` 诊断消息。

    参数:
        log_dir: 本次运行的日志目录，例如 `outputs/<run_id>/logs/`。
        console: 可选 Rich Console（默认绑定 stderr，非 TTY 关闭颜色）。
        is_tty: 可选显式覆盖终端交互判定（供测试使用）。
        progress: 可选共享 `ExperimentProgress`，向终端打警告/摘要时不撕裂进度条。
    """

    def __init__(
        self,
        log_dir: str | Path,
        *,
        console: Console | None = None,
        is_tty: bool | None = None,
        progress: ExperimentProgress | None = None,
    ) -> None:
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.run_log_path = self.log_dir / "run.log"
        self.events_path = self.log_dir / "events.jsonl"
        if console is None:
            self.console, self.is_tty = create_stderr_console(is_tty=is_tty)
        else:
            self.console = console
            self.is_tty = bool(console.is_terminal) if is_tty is None else bool(is_tty)
        self._progress = progress
        self._lock = threading.Lock()

    def attach_progress(self, progress: ExperimentProgress | None) -> None:
        with self._lock:
            self._progress = progress

    def debug(self, message: str) -> None:
        """记录 DEBUG 级文本仅到 `run.log`，不打扰终端输出。"""
        self._write_log("DEBUG", message, to_console=False)

    def info(self, message: str, *, to_console: bool = False) -> None:
        """记录 INFO 级日志到 `run.log`，仅在 `to_console=True` 时写向 stderr。"""
        self._write_log("INFO", message, to_console=to_console)

    def warning(self, message: str, *, to_console: bool = True) -> None:
        """记录 WARNING 级日志到 `run.log`，默认同步写向 stderr 提醒。"""
        self._write_log("WARNING", message, to_console=to_console, style="yellow")

    def error(self, message: str, *, to_console: bool = True) -> None:
        """记录 ERROR 级日志到 `run.log`，默认同步写向 stderr。"""
        self._write_log("ERROR", message, to_console=to_console, style="red")

    def _write_log(
        self,
        level: str,
        message: str,
        *,
        to_console: bool,
        style: str = "",
    ) -> None:
        timestamp = self._current_timestamp()
        safe_message = sanitize_log_text(message, max_len=1000)
        progress_ref: ExperimentProgress | None = None
        with self._lock:
            with self.run_log_path.open("a", encoding="utf-8") as log_file:
                log_file.write(f"[{timestamp}] [{level}] {safe_message}\n")
            progress_ref = self._progress
        if to_console:
            console_line = f"[{level}] {safe_message}" if level in {"WARNING", "ERROR"} else safe_message
            if progress_ref is not None:
                progress_ref.print_line(console_line, style=style)
            else:
                with self._lock:
                    if self.is_tty and style:
                        self.console.print(console_line, style=style, markup=False)
                    else:
                        self.console.print(console_line, markup=False)

    def log_event(
        self,
        event: str,
        payload: dict[str, Any],
        *,
        level: str = "INFO",
    ) -> None:
        """将结构化脱敏事件追加写入 `logs/events.jsonl`。"""
        record = {
            "timestamp": self._current_timestamp(),
            "level": level.upper(),
            "event": sanitize_log_text(event, max_len=100),
            "payload": sanitize_payload(payload),
        }
        with self._lock:
            with self.events_path.open("a", encoding="utf-8") as events_file:
                events_file.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _current_timestamp(self) -> str:
        """返回 UTC ISO-8601 时间戳字符串。"""
        return datetime.now(timezone.utc).isoformat()


def format_run_banner(
    *,
    action: str,
    benchmark: str,
    variant: str | None = None,
    run_id: str,
    conversations: int | None = None,
    sessions: int | None = None,
    questions: int | None = None,
    workers: int = 1,
    models: Sequence[tuple[str, str]] = (),
    server_url: str | None = None,
    server_method: str | None = None,
    server_version: str | None = None,
    streaming: bool = False,
    resume: bool = False,
) -> str:
    """构造单行紧凑启动配置摘要（仅包含非敏感运行字段）。"""
    bench_part = f"{benchmark}/{variant}" if variant else benchmark
    mode_tags = [action]
    if streaming:
        mode_tags.append("streaming")
    if resume:
        mode_tags.append("resume")
    scale_parts: list[str] = []
    if conversations is not None:
        scale_parts.append(f"convs={conversations}")
    if sessions is not None:
        scale_parts.append(f"sessions={sessions}")
    if questions is not None:
        scale_parts.append(f"questions={questions}")
    parts = [
        f"MemBridge [{'/'.join(mode_tags)}]",
        f"benchmark={bench_part}",
        f"run_id={run_id}",
        *scale_parts,
        f"workers={workers}",
    ]
    if server_method or server_version:
        parts.append(f"server={server_method or 'undeclared'}@{server_version or 'undeclared'}")
    if server_url:
        parts.append(f"url={redact_url(server_url)}")
    for role, model_name in models:
        if model_name:
            parts.append(f"{role}={model_name}")
    return " | ".join(parts)


__all__ = [
    "ExperimentProgress",
    "RunLogger",
    "create_stderr_console",
    "detect_interactive_stderr",
    "format_run_banner",
    "redact_url",
    "sanitize_log_text",
    "sanitize_payload",
]
