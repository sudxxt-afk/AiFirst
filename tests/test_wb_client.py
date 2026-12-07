from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.wb_client import WbApiError, WbClient


class RetryTest(unittest.TestCase):
    def make_client(self, outcomes):
        sleeps: list[float] = []
        client = WbClient(
            token="test-token",
            content_api_url="https://content.example",
            marketplace_api_url="https://marketplace.example",
            max_retries=3,
            min_interval_seconds=0,
            sleep=sleeps.append,
        )
        calls = {"count": 0}

        def fake_request_once(method, url, body):
            calls["count"] += 1
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        client._request_once = fake_request_once  # type: ignore[method-assign]
        return client, calls, sleeps

    def test_429_is_retried_with_backoff(self):
        client, calls, sleeps = self.make_client(
            [WbApiError(429, "too many requests"), {"ok": True}]
        )
        self.assertEqual(client.request("GET", "https://example"), {"ok": True})
        self.assertEqual(calls["count"], 2)
        self.assertEqual(len(sleeps), 1)

    def test_400_is_not_retried(self):
        client, calls, _ = self.make_client([WbApiError(400, "bad request")])
        with self.assertRaises(WbApiError):
            client.request("PUT", "https://example", {})
        self.assertEqual(calls["count"], 1)

    def test_retries_are_bounded(self):
        client, calls, _ = self.make_client(
            [WbApiError(503, "down")] * 10
        )
        with self.assertRaises(WbApiError):
            client.request("GET", "https://example")
        self.assertEqual(calls["count"], 4)  # first try + 3 retries


if __name__ == "__main__":
    unittest.main()
