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


class JsonLogger:
    """Structured log without tokens and without request/response bodies."""

    MAX_BYTES = 5_000_000
    BACKUPS = 3

    def __init__(self, log_path: Path | None, echo: bool = True):
        self.log_path = log_path
        self.echo = echo
        self._lock = threading.Lock()
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)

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

    def __call__(self, event: str, data: dict[str, Any]) -> None:
        record = {"time": now_iso(), "event": event, **data}
        line = json.dumps(record, ensure_ascii=False)
        with self._lock:
            if self.echo:
                print(line, flush=True)
            if self.log_path is not None:
                self._rotate_if_needed(len(line.encode("utf-8")) + 1)
                with self.log_path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")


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
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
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

    @property
    def last_report(self) -> dict[str, Any]:
        return self.data.get("last_report", {})
