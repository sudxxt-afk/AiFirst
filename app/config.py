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


def _env(*names: str, default: str = "") -> str:
    """First non-empty variable among names (aliases for checker settings)."""
    for name in names:
        value = os.getenv(name)
        if value is not None and value.strip():
            return value.strip()
    return default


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
    # Safety guards against a truncated export or a wrong-seller mapping.
    # 0 disables a guard.
    min_known_products_ratio: float = 0.2
    max_unknown_ratio: float = 0.9
    verify_after_update: bool = True
    stock_buffer: int = 0
    log_format: str = "auto"  # auto | pretty | json
    log_level: str = "INFO"
    log_color: str = "auto"  # auto | always | never
    alert_webhook_url: str = ""

    @classmethod
    def from_env(cls, dotenv_path: Path | None = None) -> "Config":
        _load_dotenv(dotenv_path or Path(".env"))
        warehouse_id_raw = _env("WB_WAREHOUSE_ID", "WAREHOUSE_ID")
        log_path_raw = os.getenv("LOG_PATH", "logs/service.log").strip()
        return cls(
            token=_env("WB_TOKEN", "WB_API_TOKEN", "WILDBERRIES_TOKEN"),
            content_api_url=_env(
                "WB_CONTENT_API_URL", "CONTENT_API_URL",
                default="https://content-api.wildberries.ru",
            ).rstrip("/"),
            marketplace_api_url=_env(
                "WB_MARKETPLACE_API_URL", "MARKETPLACE_API_URL",
                default="https://marketplace-api.wildberries.ru",
            ).rstrip("/"),
            common_api_url=_env(
                "WB_COMMON_API_URL", "COMMON_API_URL",
                default="https://common-api.wildberries.ru",
            ).rstrip("/"),
            warehouse_name=_env(
                "WB_WAREHOUSE_NAME", "WAREHOUSE_NAME", default="Основной склад"
            ),
            warehouse_id=int(warehouse_id_raw) if warehouse_id_raw else None,
            stocks_csv_path=Path(
                _env("STOCKS_CSV_PATH", "CSV_PATH", default="stocks.csv")
            ),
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
            min_known_products_ratio=min(
                1.0, max(0.0, _float("MIN_KNOWN_PRODUCTS_RATIO", 0.2))
            ),
            max_unknown_ratio=min(1.0, max(0.0, _float("MAX_UNKNOWN_RATIO", 0.9))),
            verify_after_update=_bool("VERIFY_AFTER_UPDATE", True),
            stock_buffer=max(0, _int("STOCK_BUFFER", 0)),
            log_format=os.getenv("LOG_FORMAT", "auto").strip().lower(),
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
            log_color=os.getenv("LOG_COLOR", "auto").strip().lower(),
            alert_webhook_url=os.getenv("ALERT_WEBHOOK_URL", "").strip(),
        )

    def validate(self) -> list[str]:
        errors: list[str] = []
        if not self.token:
            errors.append("WB_TOKEN is not set")
        if not self.warehouse_name and self.warehouse_id is None:
            errors.append("WB_WAREHOUSE_NAME or WB_WAREHOUSE_ID must be set")
        for name, url in (
            ("WB_CONTENT_API_URL", self.content_api_url),
            ("WB_MARKETPLACE_API_URL", self.marketplace_api_url),
        ):
            if not url.startswith(("https://", "http://")):
                errors.append(f"{name} must start with https://")
        if self.log_format not in {"auto", "pretty", "json"}:
            errors.append("LOG_FORMAT must be auto, pretty or json")
        if self.log_level not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
            errors.append("LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR")
        if self.log_color not in {"auto", "always", "never"}:
            errors.append("LOG_COLOR must be auto, always or never")
        if self.alert_webhook_url and not self.alert_webhook_url.startswith(
            ("https://", "http://")
        ):
            errors.append("ALERT_WEBHOOK_URL must start with https://")
        if not 1 <= self.status_port <= 65535:
            errors.append("STATUS_PORT must be between 1 and 65535")
        return errors
