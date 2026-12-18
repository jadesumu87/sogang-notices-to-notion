import sys
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import crawler
from models import (
    FailureCategory,
    ListPageResult,
    SourceCrawlResult,
    SourceSpec,
    SourceStatus,
)
from tests.test_crawler_regressions import (
    api_detail,
    api_entry,
    api_page,
)

SOURCE = SourceSpec(
    config_fk="141",
    classification="장학공지",
    list_url="https://www.sogang.ac.kr/ko/scholarship-notice",
)
API_URL = "https://www.sogang.ac.kr/api/test"


class JsonResponse:
    status = 200

    def __init__(self, body: bytes) -> None:
        self.body = body
        self.headers = Message()
        self.headers["Content-Type"] = "application/json"

    def __enter__(self) -> "JsonResponse":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def geturl(self) -> str:
        return API_URL

    def read(self, _size: int = -1) -> bytes:
        return self.body


def http_error(status: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(API_URL, status, "error", Message(), None)


def failed_result(
    termination_reason: str,
    *,
    category: FailureCategory = FailureCategory.SOURCE_PARTIAL,
    detail_failures: int = 0,
) -> SourceCrawlResult:
    return SourceCrawlResult(
        source=SOURCE,
        status=SourceStatus.DEGRADED,
        method="api",
        category=category,
        error="api_failed",
        termination_reason=termination_reason,
        detail_failures=detail_failures,
    )


def safe_result() -> SourceCrawlResult:
    return SourceCrawlResult(
        source=SOURCE,
        status=SourceStatus.SUCCESS,
        method="api",
        terminal_reached=True,
        termination_reason="natural_end",
    )


class ApiCrawlRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        environment = patch.dict(
            "os.environ",
            {
                "BBS_PAGE_SIZE": "2",
                "CRAWL_HARD_PAGE_LIMIT": "10",
                "SITE_MIN_REQUEST_INTERVAL_SECONDS": "0",
            },
        )
        environment.start()
        self.addCleanup(environment.stop)
        sleeper = patch.object(crawler, "sleep_with_run_control")
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)

    def slept_seconds(self) -> list[float]:
        return [call.args[0] for call in self.sleep.call_args_list]

    def fetch_with(self, outcomes: list[Any], *, json_api: bool) -> tuple[Any, Mock]:
        opener = Mock()
        opener.open.side_effect = outcomes
        with (
            patch.object(
                crawler, "is_safe_external_download_target", return_value=True
            ),
            patch.object(
                crawler, "build_external_download_opener", return_value=opener
            ),
        ):
            result = (
                crawler.fetch_site_json_result(API_URL)[0]
                if json_api
                else crawler.fetch_site_result(API_URL, "HTML")
            )
        return result, opener

    def crawl(self, results: list[SourceCrawlResult]) -> tuple[Any, Mock, Mock]:
        fallback_result = failed_result("page_error")
        with (
            patch.object(
                crawler, "crawl_top_items_api_result", side_effect=results
            ) as api,
            patch.object(
                crawler,
                "crawl_top_items_playwright_result",
                return_value=fallback_result,
            ) as fallback,
        ):
            result = crawler.SogangSourceAdapter().crawl(SOURCE)
        return result, api, fallback

    def test_api_404_recovers_on_retry(self) -> None:
        result, opener = self.fetch_with(
            [http_error(404), http_error(404), JsonResponse(b"{}")],
            json_api=True,
        )
        self.assertTrue(result.ok)
        self.assertEqual(opener.open.call_count, 3)
        self.assertEqual(self.slept_seconds(), [1.0, 2.0])

    def test_api_404_retry_is_bounded(self) -> None:
        attempts = crawler.SITE_FETCH_MAX_RETRIES + 1
        result, opener = self.fetch_with(
            [http_error(404) for _ in range(attempts)],
            json_api=True,
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.error, "HTTP 404")
        self.assertEqual(opener.open.call_count, attempts)

    def test_access_blocks_and_other_requests_are_not_retried(self) -> None:
        for status, json_api in ((403, True), (429, True), (404, False)):
            with self.subTest(status=status, json_api=json_api):
                result, opener = self.fetch_with(
                    [http_error(status)], json_api=json_api
                )
                self.assertFalse(result.ok)
                self.assertEqual(opener.open.call_count, 1)

    def test_transient_crawl_failures_are_read_again_without_fallback(
        self,
    ) -> None:
        for failure in (
            failed_result("page_error"),
            failed_result("detail_error"),
            failed_result("snapshot_changed"),
            failed_result("natural_end", detail_failures=1),
        ):
            with self.subTest(
                termination=failure.termination_reason,
                detail_failures=failure.detail_failures,
            ):
                self.sleep.reset_mock()
                recovered = safe_result()
                result, api, fallback = self.crawl([failure, recovered])
                self.assertIs(result, recovered)
                self.assertEqual(api.call_count, 2)
                fallback.assert_not_called()
                self.assertEqual(self.slept_seconds(), [10.0])

    def test_repeated_failures_use_fallback_with_last_api_result(self) -> None:
        failures = [failed_result("snapshot_changed") for _ in range(3)]
        with self.assertLogs(crawler.LOGGER, level="INFO") as logs:
            result, api, fallback = self.crawl(failures)
        self.assertFalse(result.write_safe)
        self.assertEqual(api.call_count, 3)
        fallback.assert_called_once()
        self.assertIs(fallback.call_args.args[5], failures[-1])
        self.assertEqual(self.slept_seconds(), [10.0, 30.0])
        self.assertEqual(
            sum("종료 사유=snapshot_changed" in line for line in logs.output),
            3,
        )

    def test_permanent_stops_are_not_read_again(self) -> None:
        for failure in (
            failed_result(
                "detail_error", category=FailureCategory.SECURITY_POLICY
            ),
            failed_result("hard_cap"),
            failed_result("time_budget", detail_failures=1),
            failed_result("request_budget"),
            failed_result("targeted_refresh_missing"),
        ):
            with self.subTest(termination=failure.termination_reason):
                _result, api, _fallback = self.crawl([failure])
                self.assertEqual(api.call_count, 1)
        self.sleep.assert_not_called()

    def test_read_again_is_skipped_without_enough_time(self) -> None:
        with patch.object(
            crawler.SourceRequestBudget, "remaining_seconds", return_value=10.0
        ):
            _result, api, fallback = self.crawl([failed_result("page_error")])
        self.assertEqual(api.call_count, 1)
        fallback.assert_called_once()
        self.sleep.assert_not_called()

    def test_notice_edited_while_reading_is_collected_from_new_snapshot(
        self,
    ) -> None:
        # 전체 수(total_count)에는 TOP 공지가 들어가지 않는다.
        before = api_page(
            [api_entry("1001", top=True), api_entry("1002")],
            terminal_verified=True,
            total_count=1,
        )
        after = api_page(
            [api_entry("1001"), api_entry("1002")],
            terminal_verified=True,
            total_count=2,
        )
        pages = [before, after, after, after]
        with (
            patch.object(
                crawler, "fetch_bbs_list_result", side_effect=pages
            ) as list_fetch,
            patch.object(
                crawler,
                "fetch_bbs_detail",
                side_effect=lambda pk_id, config_fk=None: api_detail(pk_id),
            ),
            patch.object(
                crawler, "crawl_top_items_playwright_result"
            ) as fallback,
        ):
            result = crawler.SogangSourceAdapter().crawl(SOURCE)
        self.assertTrue(result.write_safe, result.error)
        self.assertEqual(result.top_urls, [])
        self.assertEqual([item["top"] for item in result.items], [False, False])
        self.assertEqual(list_fetch.call_count, 4)
        fallback.assert_not_called()

    def crawl_with_server_page_sizes(
        self, limits: list[int]
    ) -> tuple[SourceCrawlResult, list[int]]:
        requested: list[int] = []

        def fetch_page(
            _page: int, page_size: int, config_fk: str | None = None
        ) -> ListPageResult:
            limit = limits[min(len(requested), len(limits) - 1)]
            requested.append(page_size)
            if page_size > limit:
                return ListPageResult(
                    ok=False,
                    category=FailureCategory.SOURCE_CONTRACT,
                    error=f"page_size_mismatch:{limit}!={page_size}",
                    page_size=limit,
                )
            return api_page(
                [api_entry("1001")], terminal_verified=True, total_count=1
            )

        with (
            patch.object(
                crawler, "fetch_bbs_list_result", side_effect=fetch_page
            ),
            patch.object(
                crawler,
                "fetch_bbs_detail",
                side_effect=lambda pk_id, config_fk=None: api_detail(pk_id),
            ),
        ):
            result = crawler.crawl_top_items_api_result(SOURCE, True, 0)
        return result, requested

    def test_smaller_server_page_size_is_adopted(self) -> None:
        with patch.dict("os.environ", {"BBS_PAGE_SIZE": "100"}):
            result, requested = self.crawl_with_server_page_sizes([50])
        self.assertTrue(result.write_safe, result.error)
        self.assertEqual(requested, [100, 50, 50])

    def test_page_size_is_adjusted_only_once(self) -> None:
        with patch.dict("os.environ", {"BBS_PAGE_SIZE": "100"}):
            result, requested = self.crawl_with_server_page_sizes([50, 25])
        self.assertFalse(result.write_safe)
        self.assertEqual(result.error, "page_size_mismatch:25!=50")
        self.assertEqual(requested, [100, 50])

    def test_larger_or_invalid_server_page_size_is_rejected(self) -> None:
        for server_size in (None, 0, 100, 200):
            with self.subTest(server_size=server_size):
                page = ListPageResult(
                    ok=False,
                    error=f"page_size_mismatch:{server_size}!=100",
                    page_size=server_size,
                )
                self.assertIsNone(crawler.smaller_server_page_size(page, 100))


if __name__ == "__main__":
    unittest.main()
