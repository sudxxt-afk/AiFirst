from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _load_dotenv(path: Path) -> None:
    """Load KEY=VALUE pairs from .env without overriding real environment."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def _int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return int(value)


def _float(name: str, default: float) -> float:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    return float(value)


@dataclass(frozen=True)
class Config:
    token: str
    content_api_url: str
    marketplace_api_url: str
    common_api_url: str
    warehouse_name: str
    warehouse_id: int | None
    stocks_csv_path: Path
    poll_interval_seconds: int
    status_host: str
    status_port: int
    state_path: Path
    log_path: Path | None
    batch_size: int
    max_retries: int
    request_min_interval_seconds: float
    dry_run: bool
    zero_on_missing_file: bool
    confirm_first_run: bool
    mapping_cache_ttl_seconds: int
    full_sync_interval_seconds: int

    @classmethod
    def from_env(cls, dotenv_path: Path | None = None) -> "Config":
        _load_dotenv(dotenv_path or Path(".env"))
        warehouse_id_raw = os.getenv("WB_WAREHOUSE_ID", "").strip()
        log_path_raw = os.getenv("LOG_PATH", "logs/service.log").strip()
        return cls(
            token=os.getenv("WB_TOKEN", "").strip(),
            content_api_url=os.getenv(
                "WB_CONTENT_API_URL", "https://content-api.wildberries.ru"
            ).rstrip("/"),
            marketplace_api_url=os.getenv(
                "WB_MARKETPLACE_API_URL", "https://marketplace-api.wildberries.ru"
            ).rstrip("/"),
            common_api_url=os.getenv(
                "WB_COMMON_API_URL", "https://common-api.wildberries.ru"
            ).rstrip("/"),
            warehouse_name=os.getenv("WB_WAREHOUSE_NAME", "Основной склад").strip(),
            warehouse_id=int(warehouse_id_raw) if warehouse_id_raw else None,
            stocks_csv_path=Path(os.getenv("STOCKS_CSV_PATH", "stocks.csv")),
            poll_interval_seconds=max(5, _int("POLL_INTERVAL_SECONDS", 60)),
            status_host=os.getenv("STATUS_HOST", "127.0.0.1"),
            status_port=_int("STATUS_PORT", 8080),
            state_path=Path(os.getenv("STATE_PATH", "state/state.json")),
            log_path=Path(log_path_raw) if log_path_raw else None,
            batch_size=min(1000, max(1, _int("BATCH_SIZE", 1000))),
            max_retries=max(0, _int("MAX_RETRIES", 5)),
            request_min_interval_seconds=max(
                0.0, _float("REQUEST_MIN_INTERVAL_SECONDS", 1.1)
            ),
            dry_run=_bool("DRY_RUN", False),
            zero_on_missing_file=_bool("ZERO_ON_MISSING_FILE", False),
            confirm_first_run=_bool("CONFIRM_FIRST_RUN", True),
            mapping_cache_ttl_seconds=max(0, _int("MAPPING_CACHE_TTL_SECONDS", 3600)),
            full_sync_interval_seconds=max(0, _int("FULL_SYNC_INTERVAL_SECONDS", 3600)),
        )

    def validate(self) -> list[str]:
        errors: list[str] = []
        if not self.token:
            errors.append("WB_TOKEN is not set")
        if not self.warehouse_name and self.warehouse_id is None:
            errors.append("WB_WAREHOUSE_NAME or WB_WAREHOUSE_ID must be set")
        return errors
