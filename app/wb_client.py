from __future__ import annotations

import base64
import json
import random
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable


class WbApiError(Exception):
    def __init__(self, status: int | None, message: str, request_id: str = ""):
        super().__init__(message)
        self.status = status
        self.message = message
        self.request_id = request_id

    @property
    def retryable(self) -> bool:
        return self.status is None or self.status == 429 or self.status == 406 or (
            self.status is not None and self.status >= 500
        )

    @property
    def auth_error(self) -> bool:
        return self.status in {401, 403}


@dataclass
class Warehouse:
    id: int
    name: str
    is_deleting: bool = False
    is_processing: bool = False


def token_expiry_epoch(token: str) -> int | None:
    """exp claim of a JWT token, without verifying the signature."""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload))
        exp = data.get("exp")
        return int(exp) if exp is not None else None
    except (ValueError, TypeError):
        return None


def _host(url: str) -> str:
    return url.split("/")[2] if "://" in url else url


class WbClient:
    """Small WB API client on the standard library only.

    The token is sent only in the Authorization header. It is never logged.
    """

    def __init__(
        self,
        token: str,
        content_api_url: str,
        marketplace_api_url: str,
        max_retries: int = 5,
        min_interval_seconds: float = 1.1,
        timeout_seconds: float = 30.0,
        sleep: Callable[[float], None] = time.sleep,
        logger: Callable[[str, dict], None] | None = None,
    ):
        self._token = token
        self.content_api_url = content_api_url.rstrip("/")
        self.marketplace_api_url = marketplace_api_url.rstrip("/")
        self.max_retries = max_retries
        self.min_interval_seconds = min_interval_seconds
        self.timeout_seconds = timeout_seconds
        self._sleep = sleep
        self._logger = logger or (lambda event, data: None)
        self._last_request_at = 0.0
        self._next_allowed_at: dict[str, float] = {}
        self.stats = {"requests": 0, "retries": 0, "rate_limited": 0}

    def _pace(self, url: str) -> None:
        now = time.monotonic()
        wait = self._next_allowed_at.get(_host(url), 0.0) - now
        if self.min_interval_seconds > 0:
            wait = max(
                wait,
                self._last_request_at + self.min_interval_seconds - now,
            )
        if wait > 0:
            self._sleep(wait)

    def _note_rate_limit_headers(self, url: str, headers) -> None:
        """Respect X-Ratelimit-* headers instead of guessing pauses."""
        if headers is None:
            return
        remaining = headers.get("X-Ratelimit-Remaining")
        if remaining is not None:
            try:
                if int(remaining) <= 0:
                    reset = headers.get("X-Ratelimit-Reset")
                    delay = float(reset) if reset else self.min_interval_seconds
                    self._next_allowed_at[_host(url)] = (
                        time.monotonic() + min(300.0, max(0.2, delay))
                    )
            except ValueError:
                pass

    def _request_once(self, method: str, url: str, body: dict | None) -> Any:
        self._pace(url)
        self.stats["requests"] += 1
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Authorization": self._token,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "AiFirst-WB-Stocks-Sync/1.0",
            },
        )
        self._last_request_at = time.monotonic()
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_seconds) as resp:
                self._note_rate_limit_headers(url, resp.headers)
                raw = resp.read()
                if not raw:
                    return None
                try:
                    return json.loads(raw.decode("utf-8"))
                except ValueError:
                    raise WbApiError(None, "WB API returned invalid JSON") from None
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            request_id = ""
            message = raw[:500]
            try:
                parsed = json.loads(raw)
                request_id = str(parsed.get("requestId", ""))
                message = str(
                    parsed.get("detail") or parsed.get("title") or parsed.get("message") or raw[:500]
                )
            except (ValueError, AttributeError):
                pass
            error = WbApiError(exc.code, message, request_id)
            # WB documents X-Ratelimit-Retry as the wait before a safe
            # retry; Retry-After is the generic fallback.
            error.retry_after = (  # type: ignore[attr-defined]
                exc.headers.get("X-Ratelimit-Retry")
                or exc.headers.get("Retry-After")
                if exc.headers
                else None
            )
            if exc.code == 429:
                self.stats["rate_limited"] += 1
                delay = self._retry_delay(error, 1)
                self._next_allowed_at[_host(url)] = time.monotonic() + delay
            raise error from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            raise WbApiError(None, f"network error: {exc}") from None

    def request(self, method: str, url: str, body: dict | None = None) -> Any:
        attempt = 0
        while True:
            try:
                return self._request_once(method, url, body)
            except WbApiError as exc:
                attempt += 1
                if not exc.retryable or attempt > self.max_retries:
                    raise
                self.stats["retries"] += 1
                delay = self._retry_delay(exc, attempt)
                self._logger(
                    "wb_retry",
                    {
                        "method": method,
                        "status": exc.status,
                        "attempt": attempt,
                        "delay_seconds": round(delay, 2),
                        "request_id": exc.request_id,
                    },
                )
                self._sleep(delay)

    @staticmethod
    def _retry_delay(exc: WbApiError, attempt: int) -> float:
        retry_after = getattr(exc, "retry_after", None)
        if retry_after:
            try:
                return min(300.0, max(1.0, float(retry_after)))
            except ValueError:
                try:
                    when = parsedate_to_datetime(retry_after)
                    if when.tzinfo is None:
                        when = when.replace(tzinfo=timezone.utc)
                    return min(
                        300.0,
                        max(1.0, (when - datetime.now(timezone.utc)).total_seconds()),
                    )
                except (TypeError, ValueError):
                    pass
        base = min(60.0, 2.0**attempt)
        return base + random.uniform(0, base * 0.25)

    def list_warehouses(self) -> list[Warehouse]:
        data = self.request("GET", f"{self.marketplace_api_url}/api/v3/warehouses")
        return [
            Warehouse(
                id=int(item["id"]),
                name=str(item.get("name", "")),
                is_deleting=bool(item.get("isDeleting", False)),
                is_processing=bool(item.get("isProcessing", False)),
            )
            for item in (data or [])
        ]

    def resolve_warehouse(self, name: str, warehouse_id: int | None) -> Warehouse:
        warehouses = self.list_warehouses()
        if warehouse_id is not None:
            for warehouse in warehouses:
                if warehouse.id == warehouse_id:
                    return self._check_warehouse(warehouse)
            raise WbApiError(None, f"warehouse id {warehouse_id} not found")
        def normalize(value: str) -> str:
            return " ".join(value.strip().casefold().split())

        matches = [w for w in warehouses if normalize(w.name) == normalize(name)]
        if len(matches) == 1:
            return self._check_warehouse(matches[0])
        available = ", ".join(f"{w.name} ({w.id})" for w in warehouses)
        raise WbApiError(
            None,
            f"warehouse named {name!r} not found or ambiguous. Available: {available}",
        )

    @staticmethod
    def _check_warehouse(warehouse: Warehouse) -> Warehouse:
        if warehouse.is_deleting:
            raise WbApiError(
                None, f"warehouse {warehouse.name!r} ({warehouse.id}) is being deleted"
            )
        return warehouse

    def barcode_to_chrt_map(self) -> dict[str, int]:
        """Build barcode -> chrtId from all cards (sizes[].skus -> sizes[].chrtID)."""
        mapping: dict[str, int] = {}
        cursor: dict[str, Any] = {"limit": 100}
        while True:
            body = {
                "settings": {
                    "sort": {"ascending": True},
                    "filter": {"withPhoto": -1},
                    "cursor": cursor,
                }
            }
            data = self.request(
                "POST", f"{self.content_api_url}/content/v2/get/cards/list", body
            ) or {}
            cards = data.get("cards", [])
            if not cards:
                break
            for card in cards:
                for size in card.get("sizes", []):
                    chrt_id = size.get("chrtID")
                    if chrt_id is None:
                        continue
                    for barcode in size.get("skus", []):
                        mapping[str(barcode)] = int(chrt_id)
            cur = data.get("cursor", {})
            if int(cur.get("total", 0)) < 100 or not cur.get("updatedAt") or not cur.get("nmID"):
                break
            cursor = {
                "limit": 100,
                "updatedAt": cur["updatedAt"],
                "nmID": cur["nmID"],
            }
        return mapping

    def update_stocks(self, warehouse_id: int, stocks: dict[int, int]) -> None:
        body = {
            "stocks": [
                {"chrtId": chrt_id, "amount": amount}
                for chrt_id, amount in stocks.items()
            ]
        }
        self.request(
            "PUT", f"{self.marketplace_api_url}/api/v3/stocks/{warehouse_id}", body
        )

    def get_stocks(self, warehouse_id: int, chrt_ids: list[int]) -> dict[int, int]:
        result: dict[int, int] = {}
        for start in range(0, len(chrt_ids), 1000):
            chunk = chrt_ids[start : start + 1000]
            data = self.request(
                "POST",
                f"{self.marketplace_api_url}/api/v3/stocks/{warehouse_id}",
                {"chrtIds": chunk},
            ) or {}
            for item in data.get("stocks", []):
                result[int(item["chrtId"])] = int(item["amount"])
        return result
