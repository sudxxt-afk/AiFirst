#!/usr/bin/env python3
"""Local fake of the Wildberries API for demos and integration tests.

Implements just the methods the service uses, with the same shapes:
  GET  /api/v3/warehouses
  POST /content/v2/get/cards/list
  PUT  /api/v3/stocks/{warehouseId}
  POST /api/v3/stocks/{warehouseId}

Usage:
  python3 tools/fake_wb.py --port 18080
  WB_TOKEN=demo WB_CONTENT_API_URL=http://127.0.0.1:18080 \
  WB_MARKETPLACE_API_URL=http://127.0.0.1:18080 \
  python3 -m app --once --yes --csv stocks.example.csv

Set FAKE_WB_FAIL_FIRST=429 or 406 to see retry behaviour.
"""

from __future__ import annotations

import argparse
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CARDS = [
    {
        "nmID": 1001,
        "sizes": [
            {"chrtID": 5001, "skus": ["4600000000017"]},
            {"chrtID": 5002, "skus": ["4600000000024", "4600000000031"]},
        ],
    },
    {"nmID": 1002, "sizes": [{"chrtID": 5003, "skus": ["4600000000048"]}]},
]
WAREHOUSES = [
    {"id": 1, "name": "Основной склад", "isDeleting": False, "isProcessing": False},
    {"id": 2, "name": "Склад Реутов", "isDeleting": False, "isProcessing": False},
]


class FakeWb:
    def __init__(self) -> None:
        self.stocks: dict[int, dict[int, int]] = {1: {}, 2: {}}
        self.fail_first = os.getenv("FAKE_WB_FAIL_FIRST", "")
        self.failed_once = False


def make_handler(fake: FakeWb):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, payload=None, headers=None) -> None:
            body = json.dumps(payload).encode() if payload is not None else b""
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Ratelimit-Remaining", "19")
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(length) or b"{}")

        def _maybe_fail(self) -> bool:
            if fake.fail_first and not fake.failed_once:
                fake.failed_once = True
                status = int(fake.fail_first)
                headers = {"X-Ratelimit-Retry": "1"} if status == 429 else {}
                self._send(
                    status,
                    {"code": "FakeFailure", "message": f"injected {status}"},
                    headers,
                )
                return True
            return False

        def do_GET(self):  # noqa: N802
            if self.path == "/api/v3/warehouses":
                self._send(200, WAREHOUSES)
            else:
                self._send(404, {"message": "not found"})

        def do_POST(self):  # noqa: N802
            if self.path == "/content/v2/get/cards/list":
                self._body()
                self._send(
                    200,
                    {
                        "cards": CARDS,
                        "cursor": {"total": len(CARDS), "updatedAt": "", "nmID": 0},
                    },
                )
                return
            if self.path.startswith("/api/v3/stocks/"):
                warehouse_id = int(self.path.rsplit("/", 1)[1])
                chrt_ids = self._body().get("chrtIds", [])
                current = fake.stocks.get(warehouse_id, {})
                self._send(
                    200,
                    {
                        "stocks": [
                            {"chrtId": c, "amount": current[c]}
                            for c in chrt_ids
                            if c in current
                        ]
                    },
                )
                return
            self._send(404, {"message": "not found"})

        def do_PUT(self):  # noqa: N802
            if self.path.startswith("/api/v3/stocks/"):
                if self._maybe_fail():
                    return
                warehouse_id = int(self.path.rsplit("/", 1)[1])
                for item in self._body().get("stocks", []):
                    fake.stocks.setdefault(warehouse_id, {})[item["chrtId"]] = item[
                        "amount"
                    ]
                self._send(204)
                return
            self._send(404, {"message": "not found"})

        def log_message(self, format, *args) -> None:
            pass

    return Handler


def main() -> int:
    parser = argparse.ArgumentParser(description="Fake Wildberries API")
    parser.add_argument("--port", type=int, default=18080)
    args = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(FakeWb()))
    print(f"fake WB on http://127.0.0.1:{args.port}")
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
