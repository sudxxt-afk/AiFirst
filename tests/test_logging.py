from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.state import Logger


class LoggingTest(unittest.TestCase):
    def capture(self, logger: Logger, event: str, data: dict) -> str:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            logger(event, data)
        return buffer.getvalue()

    def test_pretty_console_and_json_file(self):
        with tempfile.TemporaryDirectory() as tmp_name:
            log_path = Path(tmp_name) / "service.log"
            logger = Logger(log_path, log_format="pretty", log_color="never")
            output = self.capture(
                logger,
                "run_finished",
                {
                    "status": "ok",
                    "products": 2980,
                    "changed": 12,
                    "updated": 12,
                    "failed": 0,
                    "problems": 25,
                    "duration_seconds": 3.5,
                },
            )
            self.assertIn("✓ INFO", output)
            self.assertIn("Проход завершён: товаров 2980", output)
            self.assertIn("проблемных строк 25", output)

            record = json.loads(log_path.read_text(encoding="utf-8").strip())
            self.assertEqual(record["level"], "INFO")
            self.assertEqual(record["event"], "run_finished")
            self.assertEqual(record["products"], 2980)

    def test_error_and_retry_levels(self):
        logger = Logger(None, log_format="pretty", log_color="never")
        output = self.capture(
            logger, "run_finished", {"status": "error", "error": "file missing"}
        )
        self.assertIn("✗ ERROR", output)
        output = self.capture(
            logger,
            "wb_retry",
            {"status": 429, "attempt": 1, "delay_seconds": 3.2},
        )
        self.assertIn("↻ WARNING", output)
        self.assertIn("WB ответил 429", output)

    def test_level_filter_and_color(self):
        logger = Logger(
            None, log_format="pretty", log_level="WARNING", log_color="always"
        )
        self.assertEqual(
            self.capture(logger, "run_finished", {"status": "ok"}), ""
        )
        output = self.capture(
            logger, "wb_retry", {"status": 503, "attempt": 2, "delay_seconds": 5}
        )
        self.assertIn("\033[33m", output)

    def test_json_console_format(self):
        logger = Logger(None, log_format="json")
        output = self.capture(logger, "service_started", {"status_url": "http://x"})
        record = json.loads(output)
        self.assertEqual(record["event"], "service_started")


if __name__ == "__main__":
    unittest.main()
