"""疑似死鸡停车事件发送器：四字段载荷、eventId 幂等重试、回执映射、409 不重试、队列满。"""
from __future__ import annotations

import pytest

from app.robot_core.chassis import client as client_module
from app.robot_core.chassis.client import ChassisBridge

pytestmark = pytest.mark.no_database


def _run(monkeypatch, outcomes, payload=None, *, max_attempts=3):
    """把 outcomes 依次作为 _post_json 的结果（Exception 表示网络异常）跑一轮发送。"""
    payload = payload or {"eventId": "vision-1", "cageId": "row7-cage08", "missionId": "m-1"}
    calls: list[tuple[str, dict, float]] = []
    results: list[tuple[str, dict]] = []

    def fake_post(url, body, timeout):
        calls.append((url, dict(body), timeout))
        outcome = outcomes[min(len(calls) - 1, len(outcomes) - 1)]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(client_module, "_post_json", fake_post)
    bridge = ChassisBridge(
        "http://127.0.0.1:9101", timeout=0.2,
        vision_config={"retryBackoffSeconds": [0, 0, 0], "maxAttempts": max_attempts},
        on_stop_result=lambda event_id, result: results.append((event_id, result)))
    assert bridge.submit_stop(payload["eventId"], payload["cageId"], payload["missionId"])
    bridge._queue.put_nowait(None)
    bridge._send_loop()
    return calls, results


def test_success_posts_four_field_payload_once(monkeypatch):
    accepted = (200, {"ok": True, "event": {"eventAccepted": True, "code": "accepted"}})
    calls, results = _run(monkeypatch, [accepted])
    assert len(calls) == 1
    url, body, timeout = calls[0]
    assert url == "http://127.0.0.1:9101/api/vision/events"
    assert set(body) == {"eventId", "eventType", "cageId", "missionId"}
    assert body["eventId"] == "vision-1"
    assert body["eventType"] == "suspected_dead_chicken"
    assert body["cageId"] == "row7-cage08"
    assert body["missionId"] == "m-1"
    assert timeout == 0.2
    assert results == [("vision-1", results[0][1])]
    result = results[0][1]
    assert result["status"] == "accepted"
    assert result["attempts"] == 1
    assert result["eventAccepted"] is True


def test_retries_reuse_same_event_id_until_accepted(monkeypatch):
    outcomes = [
        TimeoutError("timed out"),
        (502, {"ok": False, "message": "upstream"}),
        (200, {"ok": True, "event": {"eventAccepted": True}}),
    ]
    calls, results = _run(monkeypatch, outcomes)
    assert len(calls) == 3
    assert {call[1]["eventId"] for call in calls} == {"vision-1"}
    assert {call[1]["cageId"] for call in calls} == {"row7-cage08"}
    result = results[0][1]
    assert result["status"] == "accepted"
    assert result["attempts"] == 3


def test_duplicate_and_same_cage_receipts_are_distinguished(monkeypatch):
    calls, results = _run(monkeypatch, [(200, {"ok": True, "event": {"duplicateEvent": True}})])
    assert len(calls) == 1
    assert results[0][1]["status"] == "duplicate"
    assert results[0][1]["duplicateEvent"] is True

    calls, results = _run(monkeypatch, [(200, {"ok": True, "event": {"sameCageAlreadyCounted": True}})])
    assert len(calls) == 1
    assert results[0][1]["status"] == "same_cage"
    assert results[0][1]["sameCageAlreadyCounted"] is True


def test_409_is_rejected_without_retry(monkeypatch):
    calls, results = _run(monkeypatch, [(409, {"ok": False, "message": "无执行中的任务"})])
    assert len(calls) == 1
    result = results[0][1]
    assert result["status"] == "rejected_409"
    assert result["httpStatus"] == 409
    assert result["lastError"] == "无执行中的任务"
    assert result["attempts"] == 1


@pytest.mark.parametrize("status", [400, 403, 415])
def test_client_errors_are_not_retried(monkeypatch, status):
    calls, results = _run(monkeypatch, [(status, {"ok": False, "message": "bad request"})])
    assert len(calls) == 1
    result = results[0][1]
    assert result["status"] == "failed"
    assert result["httpStatus"] == status
    assert result["attempts"] == 1


def test_exhausted_retries_report_failed_with_last_error(monkeypatch):
    calls, results = _run(monkeypatch, [TimeoutError("timed out")], max_attempts=3)
    assert len(calls) == 3
    result = results[0][1]
    assert result["status"] == "failed"
    assert result["attempts"] == 3
    assert "timed out" in result["lastError"]


def test_queue_full_reports_failure_without_sending():
    results: list[tuple[str, dict]] = []
    bridge = ChassisBridge(
        "http://127.0.0.1:9101",
        on_stop_result=lambda event_id, result: results.append((event_id, result)))
    for index in range(64):
        bridge._queue.put_nowait({"eventId": f"fill-{index}"})
    assert bridge.submit_stop("vision-full", "row7-cage08", "m-1") is False
    assert results == [("vision-full", {"status": "failed", "attempts": 0, "lastError": "queue_full"})]
