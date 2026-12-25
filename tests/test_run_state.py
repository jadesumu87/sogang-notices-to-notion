import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import run_state
import crawler
import notion_client
import settings
from models import (
    CrawlReport,
    DestinationConsistencyError,
    FailureCategory,
    LocalConfigurationError,
    SourceCrawlResult,
    SourceSpec,
    SourceStatus,
    SyncCounters,
    ValidationIssue,
    RunRecord,
)


def source_result(
    config_fk: str,
    status: SourceStatus,
    observed_ids,
    *,
    error: str = "",
    category: FailureCategory = FailureCategory.NONE,
) -> SourceCrawlResult:
    return SourceCrawlResult(
        source=SourceSpec(
            config_fk=config_fk,
            classification=f"분류-{config_fk}",
            list_url=f"https://www.sogang.ac.kr/{config_fk}",
        ),
        status=status,
        method="api",
        observed_count=len(observed_ids),
        observed_ids=list(observed_ids),
        category=category,
        error=error,
        terminal_reached=status in {
            SourceStatus.SUCCESS,
            SourceStatus.VALID_EMPTY,
        },
        termination_reason=(
            "natural_end"
            if status
            in {SourceStatus.SUCCESS, SourceStatus.VALID_EMPTY}
            else ""
        ),
        full_snapshot=status in {
            SourceStatus.SUCCESS,
            SourceStatus.VALID_EMPTY,
        },
    )


class RunStateTests(unittest.TestCase):
    def test_latest_run_identities_ignore_trailing_dry_runs(self):
        state = run_state.default_run_state()
        state["runs"] = [
            {
                "run_id": "real-run",
                "run_attempt": "2",
                "execution_id": "real-run:2",
                "dry_run": False,
            },
            {
                "run_id": "dry-run-1",
                "run_attempt": "1",
                "execution_id": "dry-run-1:1",
                "dry_run": True,
            },
            {
                "run_id": "dry-run-2",
                "run_attempt": "1",
                "execution_id": "dry-run-2:1",
                "dry_run": True,
            },
        ]
        state["state_checksum"] = run_state.state_checksum(state)

        projected = run_state.build_public_cache_state(state)

        self.assertEqual(
            run_state.latest_run_identities(projected),
            ("real-run:2", "real-run"),
        )
        self.assertEqual(len(projected["runs"]), 3)
        self.assertEqual(
            [record.get("dry_run") for record in projected["runs"]],
            [False, True, True],
        )
        projected["runs"].append(
            {"run_id": "invalid", "dry_run": "true"}
        )
        self.assertEqual(
            run_state.latest_run_identities(projected),
            ("", ""),
        )

    def test_full_reconcile_local_hour_defaults_and_bounds(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(settings.get_full_reconcile_local_hour(), 7)
        with patch.dict(
            os.environ,
            {"FULL_RECONCILE_LOCAL_HOUR": "invalid"},
            clear=False,
        ):
            self.assertEqual(settings.get_full_reconcile_local_hour(), 7)
        with patch.dict(
            os.environ,
            {"FULL_RECONCILE_LOCAL_HOUR": "-1"},
            clear=False,
        ):
            self.assertEqual(settings.get_full_reconcile_local_hour(), 0)
        with patch.dict(
            os.environ,
            {"FULL_RECONCILE_LOCAL_HOUR": "24"},
            clear=False,
        ):
            self.assertEqual(settings.get_full_reconcile_local_hour(), 23)

    def test_unknown_top_level_state_is_discarded(self):
        state = run_state.default_run_state()
        state["obsolete_internal_state"] = {"page_id": "example"}
        state["state_checksum"] = run_state.state_checksum(state)

        validated = run_state.validate_run_state_payload(state)

        self.assertNotIn("obsolete_internal_state", validated)
        self.assertEqual(
            validated["state_checksum"],
            run_state.state_checksum(validated),
        )

    def test_run_attempt_identity_and_record_upsert_are_idempotent(self):
        with patch.dict(
            os.environ,
            {
                "GITHUB_RUN_ID": "900",
                "GITHUB_RUN_ATTEMPT": "2",
            },
            clear=False,
        ):
            record = run_state.create_run_record(False, False)

        self.assertEqual(record.run_id, "900")
        self.assertEqual(record.run_attempt, "2")
        self.assertEqual(record.execution_id, "900:2")
        state = run_state.default_run_state()
        run_state.append_run_record(state, record)
        record.status = "failed"
        run_state.append_run_record(state, record)
        self.assertEqual(len(state["runs"]), 1)
        self.assertEqual(state["runs"][0]["status"], "failed")
        next_attempt = RunRecord(
            run_id="900",
            run_attempt="3",
            execution_id="900:3",
            scheduled_at=record.scheduled_at,
            started_at=record.started_at,
        )
        run_state.append_run_record(state, next_attempt)
        self.assertEqual(
            [value["execution_id"] for value in state["runs"]],
            ["900:2", "900:3"],
        )

    def test_pending_notice_ids_persist_in_known_set_until_recovered(self):
        state = run_state.default_run_state()
        report = CrawlReport(
            sources=[
                source_result(
                    "2",
                    SourceStatus.SUCCESS,
                    ["100"],
                )
            ]
        )
        run_state.update_state_from_report(
            state,
            report,
            False,
            {"2"},
            SyncCounters(
                unresolved_pending_notices={"2": ["99"]},
            ),
        )

        self.assertEqual(
            state["sources"]["2"]["pending_notice_ids"],
            ["99"],
        )
        self.assertEqual(
            run_state.known_ids_for_source(state, "2"),
            {"99", "100"},
        )

        run_state.update_state_from_report(
            state,
            report,
            False,
            {"2"},
            SyncCounters(
                recovered_pending_notices={"2": ["99"]},
            ),
        )
        self.assertNotIn(
            "pending_notice_ids",
            state["sources"]["2"],
        )

    def test_destination_safety_hold_persists_without_marking_success(self):
        state = run_state.default_run_state()
        state["consecutive_failures"] = 2
        report = CrawlReport(
            sources=[
                source_result(
                    "2",
                    SourceStatus.SUCCESS,
                    ["100"],
                )
            ]
        )
        hold_key = "a" * 64
        candidate_id = "c" * 64
        first_counters = SyncCounters(
            observation_run_id="run-1:1",
            observation_logical_run_id="run-1",
            destination_hold_observations={
                hold_key: {
                    "candidate_id": candidate_id,
                    "reason": "destructive_change_confirmation",
                }
            },
            destination_hold_count=1,
        )

        run_state.update_state_from_report(
            state,
            report,
            False,
            {"2"},
            first_counters,
            safety_deferred=True,
        )

        self.assertIsNone(state["last_success_at"])
        self.assertIsNotNone(state["last_partial_success_at"])
        self.assertEqual(state["consecutive_failures"], 2)
        self.assertEqual(
            state["destination_holds"][hold_key]["observations"],
            1,
        )
        state["runs"] = [
            {
                "run_id": "run-1",
                "run_attempt": "1",
                "execution_id": "run-1:1",
            }
        ]
        run_state.update_state_from_report(
            state,
            report,
            False,
            {"2"},
            SyncCounters(
                observation_run_id="run-2:1",
                observation_logical_run_id="run-2",
                destination_hold_observations={
                    hold_key: {
                        "candidate_id": candidate_id,
                        "reason": "destructive_change_confirmation",
                    }
                },
                destination_hold_count=1,
                repeated_destination_hold_count=1,
            ),
            safety_deferred=False,
        )
        self.assertEqual(
            state["destination_holds"][hold_key]["observations"],
            2,
        )
        state["runs"].append(
            {
                "run_id": "run-2",
                "run_attempt": "1",
                "execution_id": "run-2:1",
            }
        )
        run_state.update_state_from_report(
            state,
            report,
            False,
            {"2"},
            SyncCounters(
                observation_run_id="run-3:1",
                observation_logical_run_id="run-3",
                destination_hold_observations={
                    hold_key: {
                        "candidate_id": "d" * 64,
                        "reason": "destructive_change_confirmation",
                    }
                },
                destination_hold_count=1,
            ),
            safety_deferred=True,
        )
        self.assertEqual(
            state["destination_holds"][hold_key]["observations"],
            1,
        )
        run_state.update_state_from_report(
            state,
            report,
            False,
            {"2"},
            SyncCounters(
                observation_run_id="run-4:1",
                observation_logical_run_id="run-4",
            ),
        )
        self.assertEqual(state["destination_holds"], {})

    def test_same_logical_run_attempt_does_not_confirm_empty_source(self):
        state = run_state.default_run_state()
        state["sources"]["2"] = {
            "observed_ids": ["100"],
            "empty_observation_count": 1,
            "empty_last_run_id": "900:1",
            "empty_last_logical_run_id": "900",
        }
        state["runs"] = [
            {
                "run_id": "900",
                "run_attempt": "1",
                "execution_id": "900:1",
            }
        ]
        report = CrawlReport(
            sources=[
                source_result(
                    "2",
                    SourceStatus.CONFIRMED_EMPTY,
                    [],
                )
            ]
        )

        run_state.update_state_from_report(
            state,
            report,
            True,
            {"2"},
            SyncCounters(
                observation_run_id="900:2",
                observation_logical_run_id="900",
            ),
        )

        self.assertEqual(
            state["sources"]["2"]["observed_ids"],
            ["100"],
        )
        self.assertTrue(
            state["sources"]["2"]["empty_confirmation_pending"]
        )

    def test_destination_consistency_error_has_distinct_category(self):
        self.assertEqual(
            run_state.classify_exception(
                DestinationConsistencyError("목적지 커밋 검증 실패")
            ),
            FailureCategory.DESTINATION_CONTRACT,
        )

    def test_local_destination_configuration_is_not_notion_outage(self):
        auth_error = LocalConfigurationError(
            "NOTION_TOKEN과 NOTION_DB_ID를 설정해야 합니다",
            "destination_auth",
        )
        contract_error = LocalConfigurationError(
            "NOTION_SCHEMA_MIGRATION=1이 필요합니다",
            "destination_contract",
        )
        source_contract_error = LocalConfigurationError(
            "수동 복구 공지 형식이 잘못됐습니다",
            "source_contract",
        )

        self.assertEqual(
            run_state.classify_exception(auth_error),
            FailureCategory.DESTINATION_AUTH,
        )
        self.assertEqual(
            run_state.classify_exception(contract_error),
            FailureCategory.DESTINATION_CONTRACT,
        )
        self.assertEqual(
            run_state.classify_exception(source_contract_error),
            FailureCategory.SOURCE_CONTRACT,
        )
        signature = run_state.stable_exception_signature(auth_error)
        self.assertEqual(signature["origin"], "local_config")
        self.assertEqual(signature["kind"], "destination_auth")

    def test_exception_classification_preserves_failure_origin(self):
        cases = [
            (
                crawler.SourceAccessBlocked(
                    "upstream blocked",
                    status_code=403,
                ),
                FailureCategory.SECURITY_POLICY,
            ),
            (
                notion_client.NotionRequestError(
                    "Notion unavailable",
                    status_code=503,
                ),
                FailureCategory.NOTION,
            ),
            (
                notion_client.NotionRequestError(
                    "DNS lookup failed",
                    reason="dns",
                ),
                FailureCategory.NOTION,
            ),
            (
                notion_client.NotionSchemaMigrationRequired(
                    "migration required"
                ),
                FailureCategory.DESTINATION_CONTRACT,
            ),
            (
                notion_client.NotionDataSourceResolutionError(
                    "multiple data sources"
                ),
                FailureCategory.DESTINATION_CONTRACT,
            ),
        ]

        for exc, expected in cases:
            with self.subTest(exc=type(exc).__name__):
                self.assertEqual(
                    run_state.classify_exception(exc),
                    expected,
                )

    def test_incident_fingerprint_separates_exception_causes(self):
        state = run_state.default_run_state()
        first = run_state.build_incident(
            state,
            FailureCategory.INTERNAL,
            "동기화 실패",
            "첫 실패",
            exception=notion_client.NotionRequestError(
                "Notion HTTP 503",
                status_code=503,
            ),
        )
        second = run_state.build_incident(
            state,
            FailureCategory.INTERNAL,
            "동기화 실패",
            "두 번째 실패",
            exception=TypeError("sync engine contract mismatch"),
        )

        self.assertNotEqual(first["fingerprint"], second["fingerprint"])
        self.assertTrue(second["should_signal_failure"])
        self.assertEqual(second["count"], 1)

    def test_exception_signature_normalizes_dynamic_identifiers(self):
        first = run_state.stable_exception_signature(
            RuntimeError(
                "page 123456 failed at "
                "https://example.com/item/123456?token=secret"
            )
        )
        second = run_state.stable_exception_signature(
            RuntimeError(
                "page 987654 failed at "
                "https://example.com/item/987654?token=other"
            )
        )

        self.assertEqual(first, second)

    def test_incident_text_removes_signed_url_secrets(self):
        text = run_state.sanitize_incident_text(
            "실패 https://www.sogang.ac.kr/file.pdf"
            "?token=secret&signature=private#fragment"
        )

        self.assertIn("www.sogang.ac.kr/file.pdf", text)
        self.assertNotIn("secret", text)
        self.assertNotIn("signature", text)
        self.assertNotIn("private", text)

    def test_external_download_circuit_is_included_in_run_metrics(self):
        state = run_state.default_run_state()
        record = run_state.create_run_record(False, False)
        counters = SyncCounters(
            external_download_requests=1,
            external_download_stopped_reason="http_429",
            external_download_status_code=429,
            external_download_retry_after="45",
            external_download_retry_after_seconds=45.0,
            external_download_elapsed_seconds=1.25,
            external_download_host_circuits={
                "scc.sogang.ac.kr": "http_502"
            },
        )

        run_state.append_run_record(state, record, counters)

        metrics = state["runs"][-1]["metrics"]
        self.assertEqual(metrics["external_download_requests"], 1)
        self.assertEqual(
            metrics["external_download_stopped_reason"],
            "http_429",
        )
        self.assertEqual(metrics["external_download_status_code"], 429)
        self.assertEqual(
            metrics["external_download_retry_after"],
            "45",
        )
        self.assertEqual(
            metrics["external_download_retry_after_seconds"],
            45.0,
        )
        self.assertEqual(
            metrics["external_download_host_circuits"],
            {"scc.sogang.ac.kr": "http_502"},
        )

    def test_new_source_reconciles_even_with_recent_global_watermark(self):
        state = run_state.default_run_state()
        state["last_coverage_reconcile_at"] = (
            datetime.now(timezone.utc).isoformat()
        )

        self.assertTrue(
            run_state.source_reconcile_due(
                state,
                "new-source",
                7,
                datetime(2026, 8, 3, 21, 0, tzinfo=timezone.utc),
            )
        )

    def test_daily_reconcile_waits_for_local_window_without_drifting(self):
        state = run_state.default_run_state()
        state["sources"]["141"] = {
            "last_reconcile_local_date": "2026-08-03",
        }

        self.assertFalse(
            run_state.source_reconcile_due(
                state,
                "141",
                7,
                datetime(2026, 8, 3, 21, 59, tzinfo=timezone.utc),
            )
        )
        self.assertTrue(
            run_state.source_reconcile_due(
                state,
                "141",
                7,
                datetime(2026, 8, 3, 22, 0, tzinfo=timezone.utc),
            )
        )
        state["sources"]["141"]["last_reconcile_local_date"] = (
            "2026-08-04"
        )
        due, next_at, reason = run_state.source_reconcile_schedule(
            state,
            "141",
            7,
            datetime(2026, 8, 4, 3, 0, tzinfo=timezone.utc),
        )
        self.assertFalse(due)
        self.assertEqual(next_at, "2026-08-05T07:00:00+09:00")
        self.assertEqual(reason, "오늘 전체 확인 완료")

    def test_legacy_failed_reconcile_does_not_advance_local_date(self):
        state = run_state.default_run_state()
        state["sources"]["141"] = {
            "last_reconcile_attempt_at": "2026-08-04T03:56:50+00:00",
            "last_success_at": "2026-08-04T04:56:50+00:00",
            "status": "success",
        }

        run_state.materialize_reconcile_local_dates(state, ["141"])

        self.assertIsNone(
            state["sources"]["141"]["last_reconcile_local_date"]
        )
        self.assertTrue(
            run_state.source_reconcile_due(
                state,
                "141",
                7,
                datetime(2026, 8, 4, 6, 0, tzinfo=timezone.utc),
            )
        )

    def test_legacy_successful_reconcile_advances_local_date(self):
        state = run_state.default_run_state()
        state["sources"]["141"] = {
            "last_reconcile_attempt_at": "2026-08-04T03:56:50+00:00",
            "last_success_at": "2026-08-04T03:56:50+00:00",
            "status": "success",
        }

        run_state.materialize_reconcile_local_dates(state, ["141"])

        self.assertEqual(
            state["sources"]["141"]["last_reconcile_local_date"],
            "2026-08-04",
        )
        self.assertFalse(
            run_state.source_reconcile_due(
                state,
                "141",
                7,
                datetime(2026, 8, 4, 6, 0, tzinfo=timezone.utc),
            )
        )

    def test_reconcile_attempt_is_recorded_even_when_source_fails(self):
        fixed_now = "2026-07-28T00:00:00+00:00"
        state = run_state.default_run_state()
        state["sources"]["141"] = {
            "last_reconcile_local_date": "2026-07-27",
            "observed_ids": ["old"],
        }
        failed = source_result(
            "141",
            SourceStatus.FAILED,
            [],
            error="temporary_source_error",
            category=FailureCategory.SOURCE_UPSTREAM,
        )
        failed.reconcile_requested = True

        with patch.object(
            run_state,
            "utc_now_iso",
            return_value=fixed_now,
        ):
            run_state.update_state_from_report(
                state,
                CrawlReport([failed]),
                full_reconcile=True,
                applied_source_ids=set(),
            )

        self.assertEqual(
            state["sources"]["141"]["last_reconcile_attempt_at"],
            fixed_now,
        )
        self.assertEqual(
            state["sources"]["141"]["last_reconcile_local_date"],
            "2026-07-27",
        )
        self.assertTrue(
            run_state.source_reconcile_due(
                state,
                "141",
                7,
                datetime.fromisoformat(fixed_now),
            )
        )

    def test_successful_reconcile_marks_local_date_and_retries_next_window(self):
        fixed_now = "2026-07-28T03:30:00+00:00"
        state = run_state.default_run_state()
        state["sources"]["141"] = {
            "last_reconcile_local_date": "2026-07-27",
            "observed_ids": ["old"],
        }
        result = source_result("141", SourceStatus.SUCCESS, ["new"])
        result.reconcile_requested = True

        with patch.object(
            run_state,
            "utc_now_iso",
            return_value=fixed_now,
        ):
            run_state.update_state_from_report(
                state,
                CrawlReport([result]),
                full_reconcile=True,
                applied_source_ids={"141"},
            )

        self.assertEqual(
            state["sources"]["141"]["last_reconcile_local_date"],
            "2026-07-28",
        )
        self.assertFalse(
            run_state.source_reconcile_due(
                state,
                "141",
                7,
                datetime(2026, 7, 28, 12, 0, tzinfo=timezone.utc),
            )
        )
        self.assertFalse(
            run_state.source_reconcile_due(
                state,
                "141",
                7,
                datetime(2026, 7, 28, 21, 59, tzinfo=timezone.utc),
            )
        )
        self.assertTrue(
            run_state.source_reconcile_due(
                state,
                "141",
                7,
                datetime(2026, 7, 28, 22, 0, tzinfo=timezone.utc),
            )
        )

    def test_only_successful_source_checkpoint_advances(self):
        state = run_state.default_run_state()
        state["sources"] = {
            "141": {
                "observed_ids": ["141-old"],
                "last_success_at": "2026-07-01T00:00:00+00:00",
            },
            "2": {
                "observed_ids": ["2-old"],
                "last_success_at": "2026-07-01T00:00:00+00:00",
            },
        }
        report = CrawlReport(
            sources=[
                source_result("141", SourceStatus.SUCCESS, ["141-new"]),
                source_result(
                    "2",
                    SourceStatus.PARTIAL,
                    ["2-new"],
                    error="incremental_checkpoint_not_found",
                    category=FailureCategory.SOURCE_PARTIAL,
                ),
            ]
        )
        fixed_now = "2026-07-27T00:00:00+00:00"

        with patch.object(run_state, "utc_now_iso", return_value=fixed_now):
            updated = run_state.update_state_from_report(
                state,
                report,
                full_reconcile=True,
            )

        self.assertEqual(updated["sources"]["141"]["observed_ids"], ["141-new"])
        self.assertEqual(updated["sources"]["141"]["last_success_at"], fixed_now)
        self.assertEqual(
            updated["sources"]["141"]["last_reconcile_local_date"],
            "2026-07-27",
        )
        self.assertEqual(updated["sources"]["2"]["observed_ids"], ["2-old"])
        self.assertEqual(
            updated["sources"]["2"]["last_success_at"],
            "2026-07-01T00:00:00+00:00",
        )
        self.assertEqual(
            updated["sources"]["2"]["error"],
            "incremental_checkpoint_not_found",
        )
        self.assertNotIn(
            "last_reconcile_local_date",
            updated["sources"]["2"],
        )
        self.assertEqual(updated["last_partial_success_at"], fixed_now)
        self.assertIsNone(updated["last_success_at"])
        self.assertIsNone(updated["last_full_reconcile_at"])
        self.assertEqual(updated["consecutive_failures"], 1)

    def test_global_validation_block_advances_no_source_checkpoint(self):
        state = run_state.default_run_state()
        state["sources"] = {
            "141": {"observed_ids": ["141-old"]},
            "2": {"observed_ids": ["2-old"]},
        }
        report = CrawlReport(
            sources=[
                source_result("141", SourceStatus.SUCCESS, ["141-new"]),
                source_result("2", SourceStatus.SUCCESS, ["2-new"]),
            ],
            issues=[
                ValidationIssue(
                    code="cross_source_url_collision",
                    message="출처 URL 충돌",
                    source_config_fk="2",
                )
            ],
        )

        updated = run_state.update_state_from_report(
            state,
            report,
            full_reconcile=True,
        )

        self.assertEqual(
            updated["sources"]["141"]["observed_ids"],
            ["141-old"],
        )
        self.assertEqual(
            updated["sources"]["2"]["observed_ids"],
            ["2-old"],
        )
        self.assertIsNone(updated["last_partial_success_at"])
        self.assertEqual(updated["consecutive_failures"], 1)

    def test_incident_fingerprint_deduplicates_repeated_failure(self):
        state = run_state.default_run_state()
        report = CrawlReport(
            sources=[
                source_result(
                    "141",
                    SourceStatus.PARTIAL,
                    ["1001"],
                    error="repeated_page:2",
                    category=FailureCategory.SOURCE_PARTIAL,
                )
            ]
        )
        fixed_now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

        with (
            patch.dict(os.environ, {"FAILURE_REPEAT_SECONDS": "21600"}),
            patch.object(run_state, "utc_now_iso", return_value=fixed_now),
        ):
            first = run_state.build_incident(
                state,
                FailureCategory.SOURCE_PARTIAL,
                "출처 부분 실패",
                "첫 번째 요약",
                report,
            )
            self.assertTrue(run_state.mark_failure_signaled(state, first))
            second = run_state.build_incident(
                state,
                FailureCategory.SOURCE_PARTIAL,
                "출처 부분 실패",
                "표현만 달라진 두 번째 요약",
                report,
            )

        self.assertEqual(first["fingerprint"], second["fingerprint"])
        self.assertTrue(first["should_signal_failure"])
        self.assertFalse(second["should_signal_failure"])
        self.assertEqual(second["count"], 2)
        self.assertEqual(first["first_seen_at"], second["first_seen_at"])

    def test_failure_alert_follows_outage_duration(self):
        now = datetime.now(timezone.utc)

        def ago(hours):
            return None if hours is None else (
                now - timedelta(hours=hours)
            ).isoformat()

        # (마지막 성공, 첫 실패, 마지막 알림) 몇 시간 전인지와 이번에 알릴지
        cases = (
            ("정상 직후 첫 실패", 1, None, None, False),
            ("긴 예약 공백 뒤 첫 실패", 9, None, None, False),
            ("유예 안에서 이어짐", 4, 2, None, False),
            ("유예가 지나도 이어짐", 5, 4, None, True),
            ("이미 알린 장애", 10, 9, 5, False),
            ("알린 지 하루가 지남", 30, 29, 25, True),
            ("성공 기록 없음", None, None, None, True),
            ("상태 저장이 멈춰 성공이 오래됨", 25, None, None, True),
            ("성공이 오래됐지만 이미 알림", 40, 39, 3, False),
        )
        for name, success, first_failure, signaled, expected in cases:
            with self.subTest(name=name):
                state = run_state.default_run_state()
                state["last_success_at"] = ago(success)
                if first_failure is not None:
                    incident = {
                        "fingerprint": "a" * 64,
                        "first_seen_at": ago(first_failure),
                        "count": 1,
                        "occurrence_id": "b" * 32,
                    }
                    if signaled is not None:
                        incident["failure_signaled_at"] = ago(signaled)
                    state["active_incidents"]["a" * 64] = incident
                with patch.dict(
                    os.environ,
                    {
                        "FAILURE_ALERT_GRACE_SECONDS": "10800",
                        "FAILURE_REPEAT_SECONDS": "86400",
                    },
                ):
                    # 원인이 달라도 정상 실행 전까지는 같은 장애로 본다.
                    result = run_state.build_incident(
                        state,
                        FailureCategory.NOTION,
                        "새로운 원인",
                        "다른 실패",
                    )
                self.assertEqual(result["should_signal_failure"], expected)

    def test_recovery_restarts_failure_alert_grace(self):
        now = datetime.now(timezone.utc)
        state = run_state.default_run_state()
        state["last_success_at"] = (now - timedelta(hours=6)).isoformat()
        incident = run_state.build_incident(
            state, FailureCategory.NETWORK, "실패", "장애"
        )
        self.assertTrue(run_state.mark_failure_signaled(state, incident))
        run_state.clear_active_incidents(state)
        state["last_success_at"] = now.isoformat()
        repeated = run_state.build_incident(
            state, FailureCategory.NETWORK, "실패", "장애"
        )
        self.assertFalse(repeated["should_signal_failure"])
        self.assertEqual(repeated["count"], 1)

    def test_source_block_grows_only_while_it_repeats(self):
        state = run_state.default_run_state()
        blocked = source_result(
            "141",
            SourceStatus.FAILED,
            [],
            error="access_forbidden",
            category=FailureCategory.SECURITY_POLICY,
        )
        blocked.method = "api_source_circuit_open"

        def block_minutes(result=blocked):
            before = datetime.now(timezone.utc)
            run_state.update_state_from_report(
                state,
                CrawlReport([result]),
                full_reconcile=False,
                applied_source_ids=set(),
            )
            until = datetime.fromisoformat(
                state["sources"]["141"]["source_circuit_open_until"]
            )
            return round((until - before).total_seconds() / 60)

        self.assertEqual(
            [block_minutes() for _ in range(6)],
            [30, 60, 120, 240, 360, 360],
        )
        blocked.retry_after_seconds = 36000.0
        self.assertEqual(block_minutes(), 600)
        blocked.retry_after_seconds = None

        state["state_checksum"] = run_state.state_checksum(state)
        public = run_state.build_public_cache_state(state)
        self.assertEqual(public["sources"]["141"]["source_circuit_count"], 7)

        run_state.update_state_from_report(
            state,
            CrawlReport([source_result("141", SourceStatus.SUCCESS, ["1001"])]),
            full_reconcile=False,
            applied_source_ids={"141"},
        )
        self.assertNotIn("source_circuit_count", state["sources"]["141"])
        self.assertEqual(block_minutes(), 30)

    def test_undelivered_repeated_incident_is_not_suppressed(self):
        state = run_state.default_run_state()
        first = run_state.build_incident(
            state,
            FailureCategory.NOTION,
            "Notion 실패",
            "첫 번째",
        )
        second = run_state.build_incident(
            state,
            FailureCategory.NOTION,
            "Notion 실패",
            "두 번째",
        )

        self.assertTrue(first["should_signal_failure"])
        self.assertTrue(second["should_signal_failure"])

    def test_incident_fingerprint_changes_when_source_failure_changes(self):
        state = run_state.default_run_state()
        first_report = CrawlReport(
            sources=[
                source_result(
                    "141",
                    SourceStatus.PARTIAL,
                    [],
                    error="repeated_page:2",
                    category=FailureCategory.SOURCE_PARTIAL,
                )
            ]
        )
        second_report = CrawlReport(
            sources=[
                source_result(
                    "141",
                    SourceStatus.FAILED,
                    [],
                    error="HTTP 404",
                    category=FailureCategory.SOURCE_UPSTREAM,
                )
            ]
        )

        first = run_state.build_incident(
            state,
            FailureCategory.SOURCE_PARTIAL,
            "수집 실패",
            "첫 번째",
            first_report,
        )
        second = run_state.build_incident(
            state,
            FailureCategory.SOURCE_UPSTREAM,
            "수집 실패",
            "두 번째",
            second_report,
        )

        self.assertNotEqual(first["fingerprint"], second["fingerprint"])
        self.assertTrue(second["should_signal_failure"])
        self.assertEqual(second["count"], 1)

    def test_report_fingerprint_normalizes_dynamic_notice_ids(self):
        first_report = CrawlReport(
            sources=[
                source_result(
                    "141",
                    SourceStatus.PARTIAL,
                    [],
                    error="detail_snapshot_changed:123456",
                    category=FailureCategory.SOURCE_PARTIAL,
                )
            ]
        )
        second_report = CrawlReport(
            sources=[
                source_result(
                    "141",
                    SourceStatus.PARTIAL,
                    [],
                    error="detail_snapshot_changed:987654",
                    category=FailureCategory.SOURCE_PARTIAL,
                )
            ]
        )

        first = run_state.report_fingerprint(
            FailureCategory.SOURCE_PARTIAL,
            "수집 실패",
            first_report,
        )
        second = run_state.report_fingerprint(
            FailureCategory.SOURCE_PARTIAL,
            "수집 실패",
            second_report,
        )

        self.assertEqual(first, second)

    def test_report_fingerprint_preserves_distinct_http_causes(self):
        forbidden = CrawlReport(
            sources=[
                source_result(
                    "141",
                    SourceStatus.FAILED,
                    [],
                    error="fallback_browser_http_403",
                    category=FailureCategory.SOURCE_UPSTREAM,
                )
            ]
        )
        unavailable = CrawlReport(
            sources=[
                source_result(
                    "141",
                    SourceStatus.FAILED,
                    [],
                    error="fallback_browser_http_503",
                    category=FailureCategory.SOURCE_UPSTREAM,
                )
            ]
        )
        changed = CrawlReport(
            sources=[
                source_result(
                    "141",
                    SourceStatus.PARTIAL,
                    [],
                    error="detail_snapshot_changed:123456",
                    category=FailureCategory.SOURCE_PARTIAL,
                )
            ]
        )
        repeated = CrawlReport(
            sources=[
                source_result(
                    "141",
                    SourceStatus.PARTIAL,
                    [],
                    error="repeated_page_ids:123456",
                    category=FailureCategory.SOURCE_PARTIAL,
                )
            ]
        )

        self.assertNotEqual(
            run_state.report_fingerprint(
                FailureCategory.SOURCE_UPSTREAM,
                "수집 실패",
                forbidden,
            ),
            run_state.report_fingerprint(
                FailureCategory.SOURCE_UPSTREAM,
                "수집 실패",
                unavailable,
            ),
        )
        self.assertNotEqual(
            run_state.report_fingerprint(
                FailureCategory.SOURCE_PARTIAL,
                "수집 실패",
                changed,
            ),
            run_state.report_fingerprint(
                FailureCategory.SOURCE_PARTIAL,
                "수집 실패",
                repeated,
            ),
        )

    def test_report_fingerprint_separates_fatal_issue_causes(self):
        source = source_result("141", SourceStatus.SUCCESS, ["1001"])
        forbidden = CrawlReport(
            sources=[source],
            issues=[
                ValidationIssue(
                    code="external_download_circuit",
                    message=(
                        "상태 코드=403, 중단 사유=http_403"
                    ),
                )
            ],
        )
        rate_limited = CrawlReport(
            sources=[source],
            issues=[
                ValidationIssue(
                    code="external_download_circuit",
                    message=(
                        "상태 코드=429, 중단 사유=http_429"
                    ),
                )
            ],
        )
        first_quarantine = CrawlReport(
            sources=[source],
            issues=[
                ValidationIssue(
                    code="destination_pending_quarantine",
                    message="출처 격리: 141",
                    source_config_fk="141",
                )
            ],
        )
        second_quarantine = CrawlReport(
            sources=[source],
            issues=[
                ValidationIssue(
                    code="destination_pending_quarantine",
                    message="출처 격리: 2",
                    source_config_fk="2",
                )
            ],
        )

        self.assertNotEqual(
            run_state.report_fingerprint(
                FailureCategory.SECURITY_POLICY,
                "외부 파일 다운로드 안전 차단",
                forbidden,
            ),
            run_state.report_fingerprint(
                FailureCategory.SECURITY_POLICY,
                "외부 파일 다운로드 안전 차단",
                rate_limited,
            ),
        )
        self.assertNotEqual(
            run_state.report_fingerprint(
                FailureCategory.DESTINATION_CONTRACT,
                "대기 페이지 출처 격리",
                first_quarantine,
            ),
            run_state.report_fingerprint(
                FailureCategory.DESTINATION_CONTRACT,
                "대기 페이지 출처 격리",
                second_quarantine,
            ),
        )

    def test_success_clears_all_active_incidents(self):
        state = run_state.default_run_state()
        run_state.build_incident(
            state,
            FailureCategory.SOURCE_UPSTREAM,
            "출처 실패",
            "출처 장애",
        )
        run_state.build_incident(
            state,
            FailureCategory.DESTINATION_AUTH,
            "대상 실패",
            "인증 장애",
        )

        cleared = run_state.clear_active_incidents(state)

        self.assertEqual(cleared, 2)
        self.assertEqual(state["active_incidents"], {})
        self.assertEqual(state["last_incident"], {})

    def test_public_cache_preserves_only_failure_throttle_fields(self):
        state = run_state.default_run_state()
        incident = run_state.build_incident(
            state,
            FailureCategory.SOURCE_UPSTREAM,
            "출처 실패",
            "출처 장애",
        )
        self.assertTrue(run_state.mark_failure_signaled(state, incident))
        state["active_incidents"][incident["fingerprint"]][
            "private_summary"
        ] = "노출되면 안 되는 값"
        state["sources"]["141"] = {
            "backfill_active": True,
            "backfill_resume_page": 3,
            "last_reconcile_attempt_at": "2026-07-28T00:00:00+00:00",
            "last_reconcile_local_date": "2026-07-28",
            "notice_refresh_state": {
                "1001": {
                    "fingerprint": "a" * 64,
                    "published_at": "2026-07-28T00:00:00+00:00",
                    "last_detail_at": "2026-07-28T01:00:00+00:00",
                }
            },
        }
        hold_key = "b" * 64
        state["destination_holds"][hold_key] = {
            "candidate_id": "",
            "reason": "pending_refresh",
            "observations": 1,
            "last_observed_at": "2026-07-28T00:00:00+00:00",
            "last_observed_run_id": "1:1",
            "last_observed_logical_run_id": "1",
            "private_notice_id": "548926",
        }
        state["state_checksum"] = run_state.state_checksum(state)

        projected = run_state.build_public_cache_state(state)
        active = projected["active_incidents"][incident["fingerprint"]]

        self.assertEqual(
            set(active),
            run_state.ACTIVE_INCIDENT_FIELDS,
        )
        self.assertNotIn("private_summary", json.dumps(projected))
        self.assertEqual(projected["last_incident"], active)
        self.assertEqual(
            projected["sources"]["141"]["last_reconcile_attempt_at"],
            "2026-07-28T00:00:00+00:00",
        )
        self.assertNotIn("backfill_active", projected["sources"]["141"])
        self.assertNotIn("backfill_resume_page", projected["sources"]["141"])
        self.assertEqual(
            projected["sources"]["141"]["last_reconcile_local_date"],
            "2026-07-28",
        )
        self.assertEqual(
            projected["sources"]["141"]["notice_refresh_state"],
            state["sources"]["141"]["notice_refresh_state"],
        )
        self.assertEqual(
            set(projected["destination_holds"][hold_key]),
            run_state.PUBLIC_CACHE_DESTINATION_HOLD_FIELDS,
        )
        self.assertNotIn("private_notice_id", json.dumps(projected))

    def test_notice_refresh_state_advances_only_for_applied_details(self):
        state = run_state.default_run_state()
        state["sources"]["141"] = {
            "observed_ids": ["1001", "9999"],
            "notice_refresh_state": {
                "1001": {
                    "fingerprint": "a" * 64,
                    "published_at": "2026-07-28T00:00:00+00:00",
                    "last_detail_at": "2026-07-28T01:00:00+00:00",
                },
                "9999": {
                    "fingerprint": "b" * 64,
                    "published_at": "2026-01-01T00:00:00+00:00",
                },
            },
        }
        result = source_result(
            "141",
            SourceStatus.SUCCESS,
            ["1001"],
        )
        result.notice_observations = {
            "1001": {
                "fingerprint": "c" * 64,
                "published_at": "2026-07-28T00:00:00+00:00",
            }
        }
        result.detailed_notice_ids = ["1001"]
        result.notice_index_complete = True
        fixed_now = "2026-08-01T00:00:00+00:00"

        with patch.object(run_state, "utc_now_iso", return_value=fixed_now):
            run_state.update_state_from_report(
                state,
                CrawlReport([result]),
                full_reconcile=False,
                applied_source_ids={"141"},
            )

        refresh_state = state["sources"]["141"]["notice_refresh_state"]
        self.assertEqual(set(refresh_state), {"1001"})
        self.assertEqual(refresh_state["1001"]["fingerprint"], "c" * 64)
        self.assertEqual(refresh_state["1001"]["first_seen_at"], fixed_now)
        self.assertEqual(refresh_state["1001"]["last_detail_at"], fixed_now)

    def test_deferred_list_change_keeps_last_verified_fingerprint(self):
        state = run_state.default_run_state()
        state["sources"]["141"] = {
            "notice_refresh_state": {
                "1001": {"fingerprint": "a" * 64, "last_detail_at": "2026-08-01T00:00:00+00:00"},
            }
        }
        result = source_result("141", SourceStatus.SUCCESS, ["1001"])
        result.notice_observations = {"1001": {"fingerprint": "b" * 64}}
        result.notice_index_complete = True
        run_state.update_state_from_report(
            state, CrawlReport([result]), False, applied_source_ids={"141"}
        )
        self.assertEqual(
            state["sources"]["141"]["notice_refresh_state"]["1001"]["fingerprint"], "a" * 64
        )
        result.detailed_notice_ids = ["1001"]
        run_state.update_state_from_report(
            state, CrawlReport([result]), False, applied_source_ids={"141"}
        )
        self.assertEqual(
            state["sources"]["141"]["notice_refresh_state"]["1001"]["fingerprint"], "b" * 64
        )

    def test_malformed_notice_refresh_state_fails_closed(self):
        state = run_state.default_run_state()
        state["sources"]["141"] = {
            "notice_refresh_state": {
                "../1001": {
                    "fingerprint": "not-a-fingerprint",
                }
            }
        }
        state["state_checksum"] = run_state.state_checksum(state)

        with self.assertRaises(run_state.RunStateIntegrityError):
            run_state.validate_run_state_payload(state)

    def test_malformed_reconcile_local_date_fails_closed(self):
        state = run_state.default_run_state()
        state["sources"]["141"] = {
            "last_reconcile_local_date": "2026-02-30",
        }
        state["state_checksum"] = run_state.state_checksum(state)

        with self.assertRaises(run_state.RunStateIntegrityError):
            run_state.validate_run_state_payload(state)

    def test_atomic_json_write_replaces_complete_document(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "run-state.json"
            path.write_text('{"old": true}\\n', encoding="utf-8")
            payload = {
                "schema_version": 1,
                "sources": {"141": {"observed_ids": ["1001"]}},
            }
            replace_impl = os.replace

            with patch.object(
                run_state.os,
                "replace",
                wraps=replace_impl,
            ) as replace:
                run_state.write_json_atomic(path, payload)

            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), payload)
            self.assertTrue(path.read_text(encoding="utf-8").endswith("\n"))
            replace.assert_called_once()
            self.assertEqual(
                list(Path(temp_dir).glob(".run-state.json.*.tmp")),
                [],
            )

    def test_atomic_json_write_preserves_previous_state_on_serialization_failure(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "run-state.json"
            original = '{"stable": true}\n'
            path.write_text(original, encoding="utf-8")

            with self.assertRaises(TypeError):
                run_state.write_json_atomic(path, {"bad": object()})

            self.assertEqual(path.read_text(encoding="utf-8"), original)
            self.assertEqual(
                list(Path(temp_dir).glob(".run-state.json.*.tmp")),
                [],
            )

    def test_run_state_round_trip_is_checksummed(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "run-state.json"
            state = run_state.default_run_state()
            state["sources"]["141"] = {"observed_ids": ["1001"]}

            run_state.write_run_state_atomic(path, state)
            loaded = run_state.load_run_state(path)

            self.assertEqual(
                loaded["state_checksum"],
                run_state.state_checksum(loaded),
            )
            self.assertEqual(
                loaded["sources"]["141"]["observed_ids"],
                ["1001"],
            )

    def test_current_state_without_destination_holds_is_compatible(self):
        state = run_state.default_run_state()
        state.pop("destination_holds")
        state["state_checksum"] = run_state.state_checksum(state)

        validated = run_state.validate_run_state_payload(state)

        self.assertEqual(validated["destination_holds"], {})
        self.assertEqual(
            validated["state_checksum"],
            run_state.state_checksum(validated),
        )

    def test_invalid_destination_hold_state_is_rejected(self):
        valid_hold = {
            "candidate_id": "",
            "reason": "pending_refresh",
            "observations": 1,
            "last_observed_at": "2026-07-28T00:00:00+00:00",
            "last_observed_run_id": "1:1",
            "last_observed_logical_run_id": "1",
        }
        cases = {
            "raw_identity_key": (
                "2:548926",
                valid_hold,
            ),
            "unknown_reason": (
                "a" * 64,
                {**valid_hold, "reason": "unknown"},
            ),
            "pending_candidate": (
                "a" * 64,
                {**valid_hold, "candidate_id": "b" * 64},
            ),
            "invalid_destructive_candidate": (
                "a" * 64,
                {
                    **valid_hold,
                    "reason": "destructive_change_confirmation",
                    "candidate_id": "candidate",
                },
            ),
            "boolean_observation_count": (
                "a" * 64,
                {**valid_hold, "observations": True},
            ),
            "missing_execution_id": (
                "a" * 64,
                {**valid_hold, "last_observed_run_id": ""},
            ),
            "invalid_timestamp": (
                "a" * 64,
                {**valid_hold, "last_observed_at": "invalid"},
            ),
        }

        for name, (hold_key, hold) in cases.items():
            with self.subTest(name=name):
                state = run_state.default_run_state()
                state["destination_holds"] = {
                    hold_key: hold,
                }
                state["state_checksum"] = run_state.state_checksum(
                    state
                )

                with self.assertRaises(
                    run_state.RunStateIntegrityError
                ):
                    run_state.validate_run_state_payload(state)

    def test_run_state_tampering_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "run-state.json"
            state = run_state.default_run_state()
            run_state.write_run_state_atomic(path, state)
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["consecutive_failures"] = 999
            path.write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )

            with (
                patch.dict(os.environ, {"RUN_STATE_REQUIRED": "1"}),
                self.assertRaises(run_state.RunStateIntegrityError),
            ):
                run_state.load_run_state(path)

    def test_optional_invalid_run_state_starts_full_reconcile(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "run-state.json"
            path.write_text('{"schema_version": 2}', encoding="utf-8")

            loaded = run_state.load_run_state(path)

            self.assertTrue(
                run_state.should_full_reconcile(
                    loaded,
                    7,
                    ["141"],
                )
            )

    def test_v1_run_state_migrates_without_private_fields(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "run-state.json"
            path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "consecutive_failures": 2,
                        "last_exception": {
                            "message": "private-error",
                        },
                        "operations": {
                            "operation": {
                                "page_id": "private-page-id",
                            }
                        },
                        "sources": {
                            "141": {
                                "observed_ids": ["1001"],
                                "last_full_reconcile_at": (
                                    "2026-07-01T00:00:00+00:00"
                                ),
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            loaded = run_state.load_run_state(path)

            self.assertEqual(loaded["schema_version"], 2)
            self.assertEqual(
                loaded["sources"]["141"]["observed_ids"],
                ["1001"],
            )
            self.assertNotIn(
                "last_full_reconcile_at",
                loaded["sources"]["141"],
            )
            self.assertNotIn("operations", loaded)
            self.assertNotIn("last_exception", loaded)
            self.assertTrue(
                run_state.should_full_reconcile(
                    loaded,
                    7,
                    ["141"],
                )
            )

    def test_required_missing_run_state_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "missing.json"
            with (
                patch.dict(os.environ, {"RUN_STATE_REQUIRED": "1"}),
                self.assertRaises(run_state.RunStateIntegrityError),
            ):
                run_state.load_run_state(path)

    def test_empty_source_requires_two_consecutive_successful_runs(self):
        state = run_state.default_run_state()
        state["sources"]["141"] = {
            "observed_ids": ["old-1", "old-2"],
            "last_item_count": 2,
        }
        empty = source_result(
            "141",
            SourceStatus.VALID_EMPTY,
            [],
        )
        empty.reconcile_requested = True
        empty.coverage_complete = True
        empty.reconcile_complete = True
        report = CrawlReport([empty])

        run_state.update_state_from_report(
            state,
            report,
            full_reconcile=True,
            applied_source_ids={"141"},
            counters=SyncCounters(
                observation_run_id="run-1",
            ),
        )

        source_state = state["sources"]["141"]
        self.assertEqual(
            source_state["observed_ids"],
            ["old-1", "old-2"],
        )
        self.assertEqual(source_state["last_item_count"], 2)
        self.assertEqual(source_state["empty_observation_count"], 1)
        self.assertNotIn(
            "last_coverage_reconcile_at",
            source_state,
        )
        self.assertTrue(
            run_state.source_reconcile_due(
                state,
                "141",
                7,
            )
        )

        state["runs"] = [{"run_id": "run-1"}]
        run_state.update_state_from_report(
            state,
            report,
            full_reconcile=True,
            applied_source_ids={"141"},
            counters=SyncCounters(
                observation_run_id="run-2",
            ),
        )

        source_state = state["sources"]["141"]
        self.assertEqual(source_state["observed_ids"], [])
        self.assertEqual(source_state["last_item_count"], 0)
        self.assertEqual(source_state["empty_observation_count"], 2)
        self.assertIn(
            "last_coverage_reconcile_at",
            source_state,
        )
        self.assertFalse(
            run_state.source_reconcile_due(
                state,
                "141",
                7,
            )
        )

    def test_reconcile_watermark_advances_per_source(self):
        old = "2026-07-20T00:00:00+00:00"
        state = run_state.default_run_state()
        state["sources"] = {
            "141": {
                "observed_ids": ["141-old"],
                "last_coverage_reconcile_at": old,
            },
            "2": {
                "observed_ids": ["2-old"],
            },
        }
        incremental = source_result(
            "141",
            SourceStatus.SUCCESS,
            ["141-new"],
        )
        incremental.reconcile_requested = False
        reconciled = source_result(
            "2",
            SourceStatus.SUCCESS,
            ["2-new"],
        )
        reconciled.reconcile_requested = True
        reconciled.coverage_complete = True
        reconciled.reconcile_complete = False
        fixed_now = "2026-07-27T00:00:00+00:00"

        with patch.object(
            run_state,
            "utc_now_iso",
            return_value=fixed_now,
        ):
            run_state.update_state_from_report(
                state,
                CrawlReport([incremental, reconciled]),
                full_reconcile=True,
                applied_source_ids={"141", "2"},
            )

        self.assertEqual(
            state["sources"]["141"]["last_coverage_reconcile_at"],
            old,
        )
        self.assertEqual(
            state["sources"]["2"]["last_coverage_reconcile_at"],
            fixed_now,
        )
        self.assertEqual(state["last_coverage_reconcile_at"], old)

    def test_host_circuit_result_does_not_extend_existing_expiration(self):
        expires_at = "2026-07-28T06:00:00+00:00"
        state = run_state.default_run_state()
        state["sources"]["141"] = {
            "source_circuit_open_until": expires_at,
            "source_circuit_reason": "rate_limited",
        }
        result = source_result(
            "141",
            SourceStatus.FAILED,
            [],
            error="rate_limited",
            category=FailureCategory.SECURITY_POLICY,
        )
        result.method = "host_circuit_open"
        result.termination_reason = "circuit_open"
        result.retry_after_seconds = 18000.0

        run_state.update_state_from_report(
            state,
            CrawlReport([result]),
            full_reconcile=False,
            applied_source_ids=set(),
        )

        self.assertEqual(
            state["sources"]["141"]["source_circuit_open_until"],
            expires_at,
        )
        self.assertEqual(
            state["sources"]["141"]["source_circuit_reason"],
            "rate_limited",
        )


if __name__ == "__main__":
    unittest.main()
