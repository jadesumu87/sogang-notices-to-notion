import http.client
import io
import os
import sys
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import success_ping
from log import LOGGER

PING_PATH = "0c8983c9-ping-path"
PING_URL = f"https://ping.example/{PING_PATH}"


def http_error(status):
    return urllib.error.HTTPError(
        PING_URL, status, "error", Message(), io.BytesIO()
    )


class SuccessPingTests(unittest.TestCase):
    def send(self, url, responses=None):
        """요청 결과를 차례로 돌려주며 신호를 보내고 (결과, 요청, 대기, 로그)를 돌려준다."""
        environment = {} if url is None else {"SUCCESS_PING_URL": url}
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(
                success_ping.urllib.request,
                "urlopen",
                side_effect=responses or [],
            ) as urlopen,
            patch.object(success_ping.time, "sleep") as sleep,
            self.assertLogs(LOGGER, "INFO") as logs,
        ):
            LOGGER.info("시작")
            sent = success_ping.send_success_ping()
        return sent, urlopen, sleep, "\n".join(logs.output[1:])

    def test_nothing_is_sent_without_url(self):
        for url in (None, "", "   "):
            with self.subTest(url=url):
                sent, urlopen, _, logs = self.send(url)

                self.assertFalse(sent)
                urlopen.assert_not_called()
                self.assertEqual(logs, "")

    def test_url_other_than_https_is_not_requested(self):
        for url in (
            f"http://ping.example/{PING_PATH}",
            f"file:///{PING_PATH}",
            f"https:///{PING_PATH}",
            f"https://ping.example:port/{PING_PATH}",
            f"https://[ping.example/{PING_PATH}",
            f"https://ping.example/{PING_PATH} 1",
            f"https://ping.example/신호/{PING_PATH}",
            PING_PATH,
        ):
            with self.subTest(url=url):
                sent, urlopen, _, logs = self.send(url)

                self.assertFalse(sent)
                urlopen.assert_not_called()
                self.assertIn("WARNING", logs)
                self.assertNotIn(PING_PATH, logs)

    def test_request_is_sent_once_with_time_limit(self):
        sent, urlopen, sleep, logs = self.send(f" {PING_URL}\n", [MagicMock()])

        self.assertTrue(sent)
        urlopen.assert_called_once()
        self.assertEqual(urlopen.call_args.args, (PING_URL,))
        self.assertGreater(urlopen.call_args.kwargs["timeout"], 0)
        sleep.assert_not_called()
        self.assertNotIn(PING_PATH, logs)

    def test_temporary_failures_are_retried(self):
        failures = [
            urllib.error.URLError(ConnectionResetError()),
            TimeoutError(),
            http_error(503),
            http.client.RemoteDisconnected("closed"),
        ]
        sent, urlopen, sleep, logs = self.send(
            PING_URL, [*failures, MagicMock()]
        )

        self.assertTrue(sent)
        self.assertEqual(urlopen.call_count, len(failures) + 1)
        self.assertEqual(sleep.call_count, len(failures))
        self.assertNotIn("WARNING", logs)

    def test_lasting_failure_is_reported_without_raising_or_showing_url(self):
        failures = {
            "HTTP 404": lambda: http_error(404),
            "ConnectionRefusedError": lambda: urllib.error.URLError(
                ConnectionRefusedError()
            ),
            "TimeoutError": TimeoutError,
            "InvalidURL": lambda: http.client.InvalidURL(PING_URL),
        }
        for label, failure in failures.items():
            with self.subTest(label=label):
                attempts = len(success_ping.RETRY_DELAYS_SECONDS) + 1
                sent, urlopen, _, logs = self.send(
                    PING_URL, [failure() for _ in range(attempts)]
                )

                self.assertFalse(sent)
                self.assertEqual(urlopen.call_count, attempts)
                self.assertIn("WARNING", logs)
                self.assertIn(label, logs)
                self.assertNotIn(PING_PATH, logs)


if __name__ == "__main__":
    unittest.main()
