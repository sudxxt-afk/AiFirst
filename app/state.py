from __future__ import annotations

import hashlib
import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40}

_LEVEL_STYLE = {
    "DEBUG": ("·", "\033[2m"),
    "INFO": ("✓", "\033[32m"),
    "WARNING": ("⚠", "\033[33m"),
    "ERROR": ("✗", "\033[31m"),
}
_RESET = "\033[0m"
_DIM = "\033[2m"
_BOLD = "\033[1m"


def _event_level(event: str, data: dict[str, Any]) -> str:
    if event in {"status_server_failed"}:
        return "ERROR"
    if event == "token_expiring":
        return "WARNING"
    if event == "wb_retry":
        return "WARNING"
    if event == "run_finished":
        status = data.get("status")
        if status == "error":
            return "ERROR"
        if status == "partial":
            return "WARNING"
    return "INFO"


def _pretty_message(event: str, data: dict[str, Any]) -> str:
    if event == "service_started":
        return (
            f"Сервис запущен · статус {data.get('status_url')} · "
            f"файл {data.get('csv')} каждые {data.get('poll_interval_seconds')} c · "
            f"склад «{data.get('warehouse_name')}»"
            + (" · dry-run" if data.get("dry_run") else "")
        )
    if event == "token_expiring":
        days = data.get("days_left")
        if days is not None and days < 0:
            return "Токен WB истёк, выпустите новый в кабинете продавца"
        return f"Токен WB истекает через {days} дн., выпустите новый заранее"
    if event == "alert_failed":
        return f"Не удалось отправить алерт: {data.get('error')}"
    if event == "service_stopped":
        return "Сервис остановлен"
    if event == "status_server_failed":
        return (
            f"Страница статуса не поднялась на порту {data.get('port')}: "
            f"{data.get('error')}. Синхронизация продолжается"
        )
    if event == "wb_retry":
        return (
            f"WB ответил {data.get('status') or 'сетевой ошибкой'}, "
            f"повтор {data.get('attempt')} через {data.get('delay_seconds')} c"
        )
    if event == "run_started":
        return f"Проход начат · {data.get('csv')}"
    if event == "run_finished":
        status = data.get("status")
        duration = data.get("duration_seconds")
        tail = f" · {duration} c" if duration is not None else ""
        if status == "error":
            return f"Проход завершился ошибкой: {data.get('error')}{tail}"
        if status == "skipped":
            return f"Проход пропущен: {data.get('note')}{tail}"
        if status == "dry_run":
            return (
                f"Dry-run: отправилось бы {data.get('changed')} из "
                f"{data.get('products')} товаров, проблемных строк "
                f"{data.get('problems')}{tail}"
            )
        if status == "partial":
            return (
                f"Проход частично: обновлено {data.get('updated')}, "
                f"не прошло {data.get('failed')}, проблемных строк "
                f"{data.get('problems')}{tail}"
            )
        return (
            f"Проход завершён: товаров {data.get('products')}, "
            f"изменено {data.get('changed')}, обновлено {data.get('updated')}, "
            f"проблемных строк {data.get('problems')}{tail}"
        )
    details = " ".join(f"{key}={value}" for key, value in data.items())
    return f"{event} {details}".strip()


class Logger:
    """Human-readable console log, structured JSON log in the file.

    Console format is pretty in a terminal and JSON otherwise
    (LOG_FORMAT=auto|pretty|json). The file always gets JSON lines
    with rotation. Tokens and request/response bodies are never logged.
    """

    MAX_BYTES = 5_000_000
    BACKUPS = 3

    def __init__(
        self,
        log_path: Path | None,
        echo: bool = True,
        log_format: str = "auto",
        log_level: str = "INFO",
        log_color: str = "auto",
    ):
        self.log_path = log_path
        self.echo = echo
        self.log_format = log_format
        self.min_level = LEVELS.get(log_level.upper(), LEVELS["INFO"])
        self.log_color = log_color
        self._lock = threading.Lock()
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)

    def _use_pretty(self) -> bool:
        if self.log_format == "pretty":
            return True
        if self.log_format == "json":
            return False
        import sys

        return sys.stdout.isatty()

    def _use_color(self) -> bool:
        if self.log_color == "always":
            return True
        if self.log_color == "never":
            return False
        import os
        import sys

        return sys.stdout.isatty() and "NO_COLOR" not in os.environ

    def _rotate_if_needed(self, incoming_bytes: int) -> None:
        if self.log_path is None or not self.log_path.is_file():
            return
        if self.log_path.stat().st_size + incoming_bytes <= self.MAX_BYTES:
            return
        for index in range(self.BACKUPS, 0, -1):
            source = self.log_path.with_suffix(
                self.log_path.suffix + (f".{index - 1}" if index > 1 else "")
            )
            target = self.log_path.with_suffix(self.log_path.suffix + f".{index}")
            if source.is_file():
                source.replace(target)

    def format_pretty(self, event: str, data: dict[str, Any], level: str) -> str:
        icon, color = _LEVEL_STYLE.get(level, _LEVEL_STYLE["INFO"])
        if event == "wb_retry":
            icon = "↻"
        elif event == "service_started":
            icon = "▶"
        elif event == "run_started":
            icon = "…"
        elif data.get("status") == "skipped":
            icon = "•"
        elif data.get("status") == "dry_run":
            icon = "◐"
        clock = datetime.now().strftime("%H:%M:%S")
        message = _pretty_message(event, data)
        if self._use_color():
            return (
                f"{_DIM}{clock}{_RESET} {color}{icon}{_RESET} "
                f"{_BOLD}{level:<7}{_RESET} {message}"
            )
        return f"{clock} {icon} {level:<7} {message}"

    def __call__(
        self, event: str, data: dict[str, Any], level: str | None = None
    ) -> None:
        level = (level or _event_level(event, data)).upper()
        if LEVELS.get(level, LEVELS["INFO"]) < self.min_level:
            return
        record = {"time": now_iso(), "level": level, "event": event, **data}
        line = json.dumps(record, ensure_ascii=False)
        with self._lock:
            if self.echo:
                if self._use_pretty():
                    print(self.format_pretty(event, data, level), flush=True)
                else:
                    print(line, flush=True)
            if self.log_path is not None:
                self._rotate_if_needed(len(line.encode("utf-8")) + 1)
                with self.log_path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")


# Backwards-compatible name.
JsonLogger = Logger


class StateStore:
    """Persisted state: last sent stocks, barcode mapping cache, last run report."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self.data: dict[str, Any] = self._load()

    def _load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (ValueError, OSError):
            # Quarantine the broken file instead of silently losing it:
            # the service starts fresh (full sync, with confirmation),
            # and the evidence stays on disk for debugging.
            try:
                stamp = datetime.now().strftime("%Y%m%d%H%M%S")
                self.path.replace(
                    self.path.with_suffix(self.path.suffix + f".corrupt-{stamp}")
                )
            except OSError:
                pass
            return {}

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(
                json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            tmp.replace(self.path)

    @property
    def is_first_run(self) -> bool:
        return not self.data.get("last_sent_stocks")

    def context_key(
        self,
        marketplace_api_url: str,
        warehouse_id: int,
        content_api_url: str = "",
        token: str = "",
    ) -> str:
        # A different seller/token or API must not reuse another context's
        # mapping or last-sent stocks. Only a hash of the token is stored.
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16] if token else ""
        return f"{token_hash}|{content_api_url}|{marketplace_api_url}|{warehouse_id}"

    def last_sent(self, context: str) -> dict[int, int]:
        if self.data.get("context") != context:
            return {}
        return {
            int(chrt): int(amount)
            for chrt, amount in self.data.get("last_sent_stocks", {}).items()
        }

    def set_last_sent(
        self, context: str, stocks: dict[int, int], full_sync: bool = False
    ) -> None:
        self.data["context"] = context
        self.data["last_sent_stocks"] = {
            str(chrt): amount for chrt, amount in stocks.items()
        }
        if full_sync:
            self.data["last_full_sync_epoch"] = time.time()
            self.data["last_full_sync_at"] = now_iso()

    @property
    def last_full_sync_epoch(self) -> float:
        value = self.data.get("last_full_sync_epoch")
        return float(value) if isinstance(value, (int, float)) else 0.0

    def cached_mapping(self, context: str, ttl_seconds: int) -> dict[str, int] | None:
        if ttl_seconds <= 0:
            return None
        cache = self.data.get("mapping_cache") or {}
        if cache.get("context") != context:
            return None
        saved_at = cache.get("saved_at_epoch")
        if not isinstance(saved_at, (int, float)):
            return None
        if time.time() - saved_at > ttl_seconds:
            return None
        return {str(k): int(v) for k, v in cache.get("mapping", {}).items()}

    def set_mapping(self, context: str, mapping: dict[str, int]) -> None:
        self.data["mapping_cache"] = {
            "context": context,
            "saved_at_epoch": time.time(),
            "mapping": mapping,
        }

    def set_report(self, report: dict[str, Any]) -> None:
        self.data["last_report"] = report
        history = self.data.get("history") or []
        history.append(
            {
                key: report.get(key)
                for key in (
                    "run_id", "finished_at", "status", "products", "changed",
                    "updated", "failed", "duration_seconds",
                )
            }
        )
        self.data["history"] = history[-50:]

    @property
    def last_report(self) -> dict[str, Any]:
        report = dict(self.data.get("last_report", {}))
        report["history"] = self.data.get("history", [])
        return report
