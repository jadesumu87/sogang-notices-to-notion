import http.client
import os
import socket
import ssl
import sys
import unittest
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import crawler
import notion_client
import utils
from models import (
    CrawlReport,
    FailureCategory,
    SourceCrawlResult,
    SourceSpec,
    SourceStatus,
)
from run_state import (
    classify_exception,
    default_run_state,
    update_state_from_report,
)
from tests.test_external_download_security import FakeHttpsHandler
from tests.test_playwright_network_security import (
    FakePlaywright,
    FakeRequest,
    FakeRoute,
    RedirectLauncher,
    address_info,
)

SOURCE = SourceSpec(
    config_fk="141",
    classification="장학공지",
    list_url="https://www.sogang.ac.kr/ko/scholarship-notice",
)
SITE_URL = "https://www.sogang.ac.kr/api/test"
FILE_URL = "https://www.sogang.ac.kr/file-fe-prd/board/source.pdf"
OTHER_HOST = "scc.sogang.ac.kr"
OTHER_HOST_URL = f"https://{OTHER_HOST}/Download3?file=target.pdf"
PUBLIC_ADDRESS = "93.184.216.34"
PRIVATE_ADDRESS = "10.0.0.1"


def lookup_error() -> socket.gaierror:
    return socket.gaierror(
        socket.EAI_AGAIN,
        "Temporary failure in name resolution",
    )


class NotionResponse:
    def __init__(self, body: bytes, url: str) -> None:
        self.body = body
        self.url = url

    def __enter__(self) -> "NotionResponse":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def geturl(self) -> str:
        return self.url

    def read(self, _size: int = -1) -> bytes:
        return self.body


class FakeResolver:
    """앞의 failures번은 조회에 실패하고 그 뒤에는 주소를 돌려준다."""

    def __init__(
        self,
        failures: int = 0,
        *,
        address: str = PUBLIC_ADDRESS,
        failing_host: str = "",
    ) -> None:
        self.failures = failures
        self.address = address
        self.failing_host = failing_host
        self.calls: list[str] = []

    def __call__(self, host: str, _port: int, **_kwargs: Any) -> list[Any]:
        self.calls.append(host)
        if self.failing_host:
            if host == self.failing_host:
                raise lookup_error()
        elif len(self.calls) <= self.failures:
            raise lookup_error()
        return list(address_info(self.address))


class TransientNetworkTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.start(
            patch.dict(
                os.environ,
                {
                    "ATTACHMENT_ALLOWED_DOMAINS": "sogang.ac.kr",
                    "BBS_CONFIG_FKS": "141",
                    "BROWSER": "firefox",
                    "EXTERNAL_DOWNLOAD_MIN_REQUEST_INTERVAL_SECONDS": "0",
                    "FALLBACK_JITTER_SECONDS": "0",
                    "FALLBACK_MIN_INTERVAL_SECONDS": "0",
                    "SITE_MIN_REQUEST_INTERVAL_SECONDS": "0",
                },
            )
        )
        self.sleep = self.start(patch.object(crawler, "sleep_with_run_control"))
        self.start(patch.object(notion_client, "sleep_with_run_control"))

    def start(self, patcher: Any) -> Any:
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    def use_resolver(self, resolver: FakeResolver) -> FakeResolver:
        self.start(patch.object(utils.socket, "getaddrinfo", resolver))
        return resolver

    def use_opener(self, module: Any, routes: dict[str, Any]) -> FakeHttpsHandler:
        transport = FakeHttpsHandler(routes)

        def build(
            before_redirect: Callable[[str], bool] | None = None,
            ssl_context: ssl.SSLContext | None = None,
        ) -> urllib.request.OpenerDirector:
            del ssl_context
            return urllib.request.build_opener(
                transport,
                notion_client.ValidatedExternalRedirectHandler(before_redirect),
            )

        self.start(patch.object(module, "build_external_download_opener", build))
        return transport


class AddressLookupTests(TransientNetworkTestCase):
    def test_lookup_failure_is_not_reported_as_an_unsafe_address(self) -> None:
        self.use_resolver(FakeResolver(failures=1))
        with self.assertRaises(utils.HostLookupError) as raised:
            utils.is_safe_external_download_target(SITE_URL)
        self.assertEqual(raised.exception.hostname, "www.sogang.ac.kr")
        self.assertEqual(
            notion_client.transient_external_transport_reason(raised.exception),
            "dns_error",
        )
        self.assertTrue(utils.is_safe_external_download_target(SITE_URL))

    def test_unsafe_targets_are_still_rejected(self) -> None:
        resolver = self.use_resolver(FakeResolver(address=PRIVATE_ADDRESS))
        self.assertFalse(utils.is_safe_external_download_target(SITE_URL))
        self.assertEqual(len(resolver.calls), 1)
        for url in (
            "http://www.sogang.ac.kr/api/test",
            "https://www.sogang.ac.kr:8443/api/test",
            "https://attacker.example/api/test",
        ):
            with self.subTest(url=url):
                self.assertFalse(utils.is_safe_external_download_target(url))
        self.assertEqual(len(resolver.calls), 1)


class SiteFetchTests(TransientNetworkTestCase):
    def test_lookup_failure_recovers_on_retry(self) -> None:
        self.use_resolver(FakeResolver(failures=2))
        transport = self.use_opener(crawler, {SITE_URL: (200, {}, b"ok")})
        result = crawler.fetch_site_result(SITE_URL, "시험")
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.body, b"ok")
        self.assertEqual(result.attempts, 3)
        self.assertEqual(transport.requested_urls, [SITE_URL])
        self.assertEqual(
            [call.args[0] for call in self.sleep.call_args_list],
            [1.0, 2.0],
        )

    def test_persistent_lookup_failure_is_a_network_failure(self) -> None:
        attempts = crawler.SITE_FETCH_MAX_RETRIES + 1
        resolver = self.use_resolver(FakeResolver(failures=attempts))
        transport = self.use_opener(crawler, {})
        result = crawler.fetch_site_result(SITE_URL, "시험")
        self.assertFalse(result.ok)
        self.assertEqual(result.category, FailureCategory.NETWORK)
        self.assertEqual(result.error, "dns_error")
        self.assertEqual(len(resolver.calls), attempts)
        self.assertEqual(transport.requested_urls, [])

    def test_private_address_is_a_security_violation_without_retry(self) -> None:
        resolver = self.use_resolver(FakeResolver(address=PRIVATE_ADDRESS))
        transport = self.use_opener(crawler, {})
        result = crawler.fetch_site_result(SITE_URL, "시험")
        self.assertEqual(result.category, FailureCategory.SECURITY_POLICY)
        self.assertEqual(result.error, "unsafe_site_target")
        self.assertEqual(result.attempts, 0)
        self.assertEqual(len(resolver.calls), 1)
        self.assertEqual(transport.requested_urls, [])
        self.sleep.assert_not_called()

    def test_dropped_connections_are_retried_and_never_escape(self) -> None:
        self.use_resolver(FakeResolver())
        cases: tuple[tuple[BaseException, str], ...] = (
            (http.client.RemoteDisconnected("closed"), "remote_disconnected"),
            (ConnectionResetError(104, "reset"), "connection_error"),
            (
                urllib.error.URLError(ConnectionRefusedError(111, "refused")),
                "connection_error",
            ),
            (ssl.SSLEOFError(8, "unexpected eof"), "protocol_error"),
            (urllib.error.URLError(lookup_error()), "dns_error"),
            (socket.timeout("timed out"), "timeout"),
        )
        attempts = crawler.SITE_FETCH_MAX_RETRIES + 1
        for error, reason in cases:
            with self.subTest(error=type(error).__name__, reason=reason):
                opener = Mock()
                opener.open.side_effect = error
                with patch.object(
                    crawler,
                    "build_external_download_opener",
                    return_value=opener,
                ):
                    result = crawler.fetch_site_result(SITE_URL, "시험")
                self.assertEqual(result.category, FailureCategory.NETWORK)
                self.assertEqual(result.error, reason)
                self.assertEqual(result.attempts, attempts)
                self.assertEqual(opener.open.call_count, attempts)

    def test_certificate_failure_is_reported_without_retry(self) -> None:
        self.use_resolver(FakeResolver())
        error = ssl.SSLCertVerificationError(1, "certificate verify failed")
        for raised in (error, urllib.error.URLError(error)):
            with self.subTest(raised=type(raised).__name__):
                opener = Mock()
                opener.open.side_effect = raised
                with patch.object(
                    crawler,
                    "build_external_download_opener",
                    return_value=opener,
                ):
                    result = crawler.fetch_site_result(SITE_URL, "시험")
                self.assertFalse(result.ok)
                self.assertEqual(result.category, FailureCategory.NETWORK)
                self.assertEqual(opener.open.call_count, 1)

    def test_redirect_target_lookup_failure_is_a_network_failure(self) -> None:
        self.use_resolver(FakeResolver(failing_host=OTHER_HOST))
        transport = self.use_opener(
            crawler,
            {SITE_URL: (302, {"Location": OTHER_HOST_URL}, b"")},
        )
        result = crawler.fetch_site_result(SITE_URL, "시험")
        self.assertEqual(result.category, FailureCategory.NETWORK)
        self.assertEqual(result.error, "dns_error")
        self.assertEqual(set(transport.requested_urls), {SITE_URL})

    def test_redirect_to_private_address_is_still_blocked(self) -> None:
        def resolve(host: str, _port: int, **_kwargs: Any) -> list[Any]:
            return list(
                address_info(
                    PRIVATE_ADDRESS if host == OTHER_HOST else PUBLIC_ADDRESS
                )
            )

        self.start(patch.object(utils.socket, "getaddrinfo", resolve))
        transport = self.use_opener(
            crawler,
            {SITE_URL: (302, {"Location": OTHER_HOST_URL}, b"")},
        )
        result = crawler.fetch_site_result(SITE_URL, "시험")
        self.assertEqual(result.category, FailureCategory.SECURITY_POLICY)
        self.assertEqual(result.error, "unsafe_redirect_target")
        self.assertEqual(transport.requested_urls, [SITE_URL])


class SourceCircuitTests(TransientNetworkTestCase):
    def crawl_and_store(self, state: dict[str, Any]) -> SourceCrawlResult:
        report: CrawlReport = crawler.crawl_sources(
            source_state_by_source=state["sources"],
        )
        update_state_from_report(state, report, full_reconcile=False)
        return report.sources[0]

    def test_lookup_outage_does_not_block_the_next_run(self) -> None:
        state = default_run_state()
        with patch.object(
            utils.socket,
            "getaddrinfo",
            side_effect=lookup_error(),
        ):
            failed = self.crawl_and_store(state)
        self.assertFalse(failed.write_safe)
        self.assertEqual(failed.category, FailureCategory.NETWORK)
        self.assertIn("dns_error", failed.error)
        self.assertNotIn("source_circuit_open_until", state["sources"]["141"])

        recovered = SourceCrawlResult(
            source=SOURCE,
            status=SourceStatus.SUCCESS,
            method="api",
            terminal_reached=True,
            termination_reason="natural_end",
        )
        with patch.object(
            crawler,
            "crawl_top_items_api_result",
            return_value=recovered,
        ) as api:
            result = crawler.crawl_sources(
                source_state_by_source=state["sources"],
            ).sources[0]
        api.assert_called_once()
        self.assertTrue(result.write_safe)

    def test_private_address_still_blocks_the_source(self) -> None:
        self.use_resolver(FakeResolver(address=PRIVATE_ADDRESS))
        state = default_run_state()
        blocked = self.crawl_and_store(state)
        self.assertEqual(blocked.category, FailureCategory.SECURITY_POLICY)
        self.assertEqual(
            state["sources"]["141"]["source_circuit_reason"],
            "unsafe_site_target",
        )
        self.assertEqual(
            self.crawl_and_store(state).method,
            "source_circuit_open",
        )


class BrowserFallbackTests(TransientNetworkTestCase):
    def crawl_with_browser(
        self,
        resolver: Callable[..., Any],
    ) -> tuple[SourceCrawlResult, Mock, RedirectLauncher]:
        original = SourceCrawlResult(
            source=SOURCE,
            status=SourceStatus.FAILED,
            method="api",
            category=FailureCategory.NETWORK,
            error="dns_error",
        )
        http_result = SourceCrawlResult(
            source=SOURCE,
            status=SourceStatus.FAILED,
            method="fallback_http",
            category=FailureCategory.NETWORK,
            error="dns_error",
        )
        launcher = RedirectLauncher(SOURCE.list_url + "?page=1")
        self.use_opener(crawler, {})
        with (
            patch.dict(os.environ, {"BROWSER": "chromium"}),
            patch("playwright.sync_api.sync_playwright", FakePlaywright),
            patch.object(crawler, "get_browser_launcher", return_value=launcher),
            patch.object(crawler, "resolve_public_network_address_info", resolver),
            patch.object(
                crawler,
                "crawl_top_items_http_result",
                return_value=http_result,
            ) as http_fallback,
        ):
            result = crawler.crawl_top_items_playwright_result(
                SOURCE,
                True,
                0,
                set(),
                False,
                original,
            )
        return result, http_fallback, launcher

    def test_lookup_failure_is_never_a_security_violation(self) -> None:
        # 조회가 몇 번째에서 실패하든 같은 결론이어야 한다.
        for healthy_lookups in range(4):
            with self.subTest(healthy_lookups=healthy_lookups):
                calls = 0

                def resolve(hostname: str, _port: int) -> tuple[Any, ...]:
                    nonlocal calls
                    calls += 1
                    if calls > healthy_lookups:
                        raise utils.HostLookupError(hostname, lookup_error())
                    return address_info(PUBLIC_ADDRESS)

                result, http_fallback, launcher = self.crawl_with_browser(resolve)
                self.assertGreater(calls, healthy_lookups)
                self.assertNotEqual(
                    result.category,
                    FailureCategory.SECURITY_POLICY,
                )
                http_fallback.assert_called_once()
                self.assertEqual(
                    bool(launcher.launch_kwargs),
                    healthy_lookups >= 2,
                )

    def test_private_address_is_still_a_security_violation(self) -> None:
        result, http_fallback, launcher = self.crawl_with_browser(
            lambda _hostname, _port: (),
        )
        self.assertEqual(result.category, FailureCategory.SECURITY_POLICY)
        self.assertEqual(result.error, "fallback_browser_unsafe_source")
        http_fallback.assert_not_called()
        self.assertEqual(launcher.launch_kwargs, {})

    def test_lookup_failure_rejects_only_the_affected_request(self) -> None:
        def fail(hostname: str, _port: int) -> tuple[Any, ...]:
            raise utils.HostLookupError(hostname, lookup_error())

        for resource_type, document_error in (("document", "dns_error"), ("script", "")):
            with self.subTest(resource_type=resource_type):
                guard = crawler.PlaywrightNetworkGuard(
                    "www.sogang.ac.kr",
                    address_info(PUBLIC_ADDRESS),
                    None,
                    resolver=fail,
                )
                route = FakeRoute()
                guard.handle_route(
                    route,
                    FakeRequest(SOURCE.list_url, resource_type),
                )
                self.assertEqual(route.action, "abort")
                self.assertEqual(guard.security_error, "")
                self.assertEqual(guard.document_error, document_error)


class ExternalDownloadTests(TransientNetworkTestCase):
    def download(self, url: str) -> tuple[Any, dict[str, str]]:
        with notion_client.external_download_run_scope(force_new=True) as policy:
            result = notion_client.download_file_bytes(url)
            return result, policy.snapshot()["host_circuits"]

    def test_lookup_failure_recovers_on_retry(self) -> None:
        self.use_resolver(FakeResolver(failures=2))
        self.use_opener(
            notion_client,
            {FILE_URL: (200, {"Content-Type": "application/pdf"}, b"pdf")},
        )
        result, circuits = self.download(FILE_URL)
        self.assertEqual(result, (b"pdf", "application/pdf"))
        self.assertEqual(circuits, {})

    def test_persistent_lookup_failure_defers_only_that_host(self) -> None:
        self.use_resolver(FakeResolver(failing_host=OTHER_HOST))
        transport = self.use_opener(notion_client, {})
        result, circuits = self.download(OTHER_HOST_URL)
        self.assertEqual(result, (None, None))
        self.assertEqual(circuits, {OTHER_HOST: "dns_error"})
        self.assertEqual(transport.requested_urls, [])

    def test_redirect_lookup_failure_defers_only_the_target_host(self) -> None:
        self.use_resolver(FakeResolver(failing_host=OTHER_HOST))
        self.use_opener(
            notion_client,
            {FILE_URL: (302, {"Location": OTHER_HOST_URL}, b"")},
        )
        result, circuits = self.download(FILE_URL)
        self.assertEqual(result, (None, None))
        self.assertEqual(circuits, {OTHER_HOST: "dns_error"})


class NotionRequestTests(TransientNetworkTestCase):
    PAGE_URL = "https://api.notion.com/v1/pages/page-id"
    CREATE_URL = "https://api.notion.com/v1/pages"

    def request(
        self,
        method: str,
        url: str,
        outcomes: list[Any],
    ) -> tuple[Any, int]:
        with (
            patch.object(notion_client, "wait_for_notion_request_slot"),
            patch.object(
                notion_client,
                "open_notion_request",
                side_effect=outcomes,
            ) as opened,
        ):
            try:
                result: Any = notion_client.notion_request(method, url, "t", {})
            except notion_client.NotionRequestError as exc:
                result = exc
        return result, opened.call_count

    def test_dropped_connection_is_retried_for_repeatable_requests(self) -> None:
        for method, url in (
            ("GET", self.PAGE_URL),
            ("PATCH", self.PAGE_URL),
            ("DELETE", "https://api.notion.com/v1/blocks/block-id"),
        ):
            for error in (
                http.client.RemoteDisconnected("closed"),
                ConnectionResetError(104, "reset"),
                ssl.SSLEOFError(8, "unexpected eof"),
                http.client.IncompleteRead(b"{"),
                urllib.error.URLError(lookup_error()),
                socket.timeout("timed out"),
            ):
                with self.subTest(method=method, error=type(error).__name__):
                    response = NotionResponse(b'{"ok": true}', url)
                    result, count = self.request(method, url, [error, response])
                    self.assertEqual(result, {"ok": True})
                    self.assertEqual(count, 2)

    def test_truncated_response_is_read_again(self) -> None:
        result, count = self.request(
            "GET",
            self.PAGE_URL,
            [
                NotionResponse(b'{"ok": tr', self.PAGE_URL),
                NotionResponse(b'{"ok": true}', self.PAGE_URL),
            ],
        )
        self.assertEqual(result, {"ok": True})
        self.assertEqual(count, 2)

    def test_create_is_repeated_only_when_it_never_reached_notion(self) -> None:
        unsent = (
            urllib.error.URLError(lookup_error()),
            urllib.error.URLError(ConnectionRefusedError(111, "refused")),
        )
        for error in unsent:
            with self.subTest(unsent=str(error.reason)):
                response = NotionResponse(b'{"ok": true}', self.CREATE_URL)
                result, count = self.request(
                    "POST", self.CREATE_URL, [error, response]
                )
                self.assertEqual(result, {"ok": True})
                self.assertEqual(count, 2)
        ambiguous: tuple[tuple[BaseException, str], ...] = (
            (http.client.RemoteDisconnected("closed"), "remote_disconnected"),
            (ConnectionResetError(104, "reset"), "connection_error"),
            (socket.timeout("timed out"), "timeout"),
            (
                urllib.error.URLError(ConnectionResetError(104, "reset")),
                "connection_error",
            ),
        )
        for error, reason in ambiguous:
            with self.subTest(ambiguous=type(error).__name__):
                result, count = self.request("POST", self.CREATE_URL, [error])
                self.assertIsInstance(result, notion_client.NotionRequestError)
                self.assertEqual(result.reason, reason)
                self.assertEqual(count, 1)

    def test_persistent_outage_ends_with_a_notion_error(self) -> None:
        attempts = notion_client.NOTION_MAX_RETRIES + 1
        result, count = self.request(
            "GET",
            self.PAGE_URL,
            [http.client.RemoteDisconnected("closed") for _ in range(attempts)],
        )
        self.assertIsInstance(result, notion_client.NotionRequestError)
        self.assertEqual(count, attempts)
        self.assertEqual(classify_exception(result), FailureCategory.NOTION)


if __name__ == "__main__":
    unittest.main()
