"""ChassisBridge 排号对齐：按拍摄时刻取最近样本，处理 aisle/transfer/unknown 与超时。"""
from __future__ import annotations

import pytest

from app.robot_core.chassis.client import ChassisBridge

pytestmark = pytest.mark.no_database


def _bridge(samples=(), tolerance: float = 2.0):
    bridge = ChassisBridge("http://127.0.0.1:9101", row_tolerance=tolerance)
    for received, test in samples:
        bridge._samples.append({"received": received, "test": test})
    return bridge


def _aisle_test(row_no=7, *, mode="mission", mission_id="m-17"):
    return {
        "mode": mode,
        "missionId": mission_id,
        "missionStepNumber": 3,
        "phase": "following",
        "cameraLocation": {
            "kind": "aisle", "rowNo": row_no, "fromCard": 6, "toCard": 1,
            "sampledAtUtc": "2026-12-27T00:00:00Z",
        },
    }


def test_aisle_row_aligned_to_nearest_sample():
    bridge = _bridge([
        (98.0, _aisle_test(3, mission_id="m-old")),
        (100.2, _aisle_test(7, mission_id="m-new")),
    ])
    sample = bridge.aligned_sample(100.5)
    assert sample["status"] == "ok"
    assert sample["rowNo"] == 7
    assert sample["kind"] == "aisle"
    assert sample["missionId"] == "m-new"
    assert sample["missionStepNumber"] == 3
    assert sample["fromCard"] == 6 and sample["toCard"] == 1
    assert sample["phase"] == "following"
    assert sample["sampledOffsetMs"] == pytest.approx(-300.0, abs=0.5)


def test_transfer_and_unknown_are_unverified_without_row():
    for kind in ("transfer", "unknown"):
        test = {"mode": "mission", "missionId": "m-1", "cameraLocation": {"kind": kind, "rowNo": None}}
        sample = _bridge([(100.0, test)]).aligned_sample(100.2)
        assert sample["status"] == "unverified"
        assert sample["rowNo"] is None
        assert sample["kind"] == kind
        assert sample["missionId"] == "m-1"


def test_invalid_row_numbers_are_unverified():
    for bad in (0, -1, True, "7", 7.0):
        test = {"mode": "mission", "missionId": "m-1", "cameraLocation": {"kind": "aisle", "rowNo": bad}}
        sample = _bridge([(100.0, test)]).aligned_sample(100.0)
        assert sample["status"] == "unverified"
        assert sample["rowNo"] is None


def test_non_mission_mode_has_no_mission_id():
    test = _aisle_test(7, mode="manual", mission_id="m-ignored")
    sample = _bridge([(100.0, test)]).aligned_sample(100.0)
    assert sample["status"] == "ok"
    assert sample["rowNo"] == 7
    assert sample["missionId"] is None


def test_stale_or_missing_samples_are_unverified():
    bridge = _bridge([(10.0, _aisle_test(7))], tolerance=2.0)
    stale = bridge.aligned_sample(20.0)
    assert stale["status"] == "unverified"
    assert stale["rowNo"] is None
    assert stale["kind"] is None
    assert stale["missionId"] is None
    empty = _bridge().aligned_sample(10.0)
    assert empty["status"] == "unverified"
    assert empty["rowNo"] is None
