from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class JsonLogger:
    """Structured log without tokens and without request/response bodies."""

    def __init__(self, log_path: Path | None):
        self.log_path = log_path
        self._lock = threading.Lock()
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)

    def __call__(self, event: str, data: dict[str, Any]) -> None:
        record = {"time": now_iso(), "event": event, **data}
        line = json.dumps(record, ensure_ascii=False)
        with self._lock:
            print(line, flush=True)
            if self.log_path is not None:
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

    def context_key(self, marketplace_api_url: str, warehouse_id: int) -> str:
        return f"{marketplace_api_url}|{warehouse_id}"

    def last_sent(self, context: str) -> dict[int, int]:
        if self.data.get("context") != context:
            return {}
        return {
            int(chrt): int(amount)
            for chrt, amount in self.data.get("last_sent_stocks", {}).items()
        }

    def set_last_sent(self, context: str, stocks: dict[int, int]) -> None:
        self.data["context"] = context
        self.data["last_sent_stocks"] = {
            str(chrt): amount for chrt, amount in stocks.items()
        }
        self.data["last_full_sync_at"] = now_iso()

    def cached_mapping(self, context: str, ttl_seconds: int) -> dict[str, int] | None:
        if ttl_seconds <= 0:
            return None
        cache = self.data.get("mapping_cache") or {}
        if cache.get("context") != context:
            return None
        saved_at = cache.get("saved_at_epoch")
        if not isinstance(saved_at, (int, float)):
            return None
        import time

        if time.time() - saved_at > ttl_seconds:
            return None
        return {str(k): int(v) for k, v in cache.get("mapping", {}).items()}

    def set_mapping(self, context: str, mapping: dict[str, int]) -> None:
        import time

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
