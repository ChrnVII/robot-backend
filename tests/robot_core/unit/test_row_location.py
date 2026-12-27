"""9101 state matching must use the frame capture time and reject ambiguity."""
from datetime import datetime, timedelta, timezone
import unittest

import pytest

from app.robot_core.inspection.row_location import RowLocationSampler

pytestmark = pytest.mark.no_database


class FakeRowSampler(RowLocationSampler):
    def __init__(self, responses, **kwargs):
        super().__init__(**kwargs)
        self.responses = iter(responses)

    def _fetch(self):
        value = next(self.responses)
        if isinstance(value, Exception):
            raise value
        return value


def state(at, *, kind="aisle", row=7, mission="mission-1", step=3):
    return {
        "kind": kind,
        "rowNo": row,
        "fromCard": 6,
        "toCard": 1,
        "sampledAtUtc": at.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "missionId": mission,
        "missionStepNumber": step,
    }


class RowLocationTest(unittest.TestCase):
    def setUp(self):
        self.capture = datetime.now(timezone.utc)

    def test_matches_nearest_valid_sample_and_reports_signed_offset(self):
        sampler = FakeRowSampler([state(self.capture + timedelta(milliseconds=180))])
        sampler.sample_once()
        matched = sampler.match(self.capture)
        self.assertEqual(matched["rowStatus"], "ok")
        self.assertEqual(matched["rowNo"], 7)
        self.assertEqual(matched["rowMissionId"], "mission-1")
        self.assertAlmostEqual(matched["rowSampledOffsetMs"], 180, delta=2)

    def test_transfer_state_is_unverified(self):
        sampler = FakeRowSampler([state(self.capture, kind="transfer", row=None)])
        sampler.sample_once()
        matched = sampler.match(self.capture)
        self.assertEqual(matched["rowStatus"], "unverified")
        self.assertIsNone(matched["rowNo"])
        self.assertEqual(matched["rowReviewReason"], "state_transfer")

    def test_stale_sample_is_not_reused(self):
        sampler = FakeRowSampler([state(self.capture - timedelta(seconds=2))])
        sampler.sample_once()
        matched = sampler.match(self.capture)
        self.assertEqual(matched["rowReviewReason"], "chassis_sample_stale")

    def test_step_change_around_capture_is_ambiguous(self):
        sampler = FakeRowSampler([
            state(self.capture - timedelta(milliseconds=120), step=3),
            state(self.capture + timedelta(milliseconds=140), step=4),
        ])
        sampler.sample_once()
        sampler.sample_once()
        matched = sampler.match(self.capture)
        self.assertEqual(matched["rowReviewReason"], "state_transition_near_capture")

    def test_outage_near_capture_is_not_filled_from_old_row(self):
        sampler = FakeRowSampler([TimeoutError("offline")])
        sampler.sample_once()
        matched = sampler.match(self.capture)
        self.assertEqual(matched["rowReviewReason"], "chassis_timeout")

    def test_missing_mission_context_is_unverified(self):
        sampler = FakeRowSampler([state(self.capture, mission=None)])
        sampler.sample_once()
        matched = sampler.match(self.capture)
        self.assertEqual(matched["rowReviewReason"], "missing_mission_context")


if __name__ == "__main__":
    unittest.main()
