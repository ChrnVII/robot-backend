"""巡检报告生成单元测试：PDF 产物、事件、相机统计、缺失说明、笼号手改。"""
import json
import tempfile
import unittest
from pathlib import Path

import cv2
import numpy as np
import pytest

from app.services import inspection_report as report

pytestmark = pytest.mark.no_database


def _jpeg_bytes():
    image = np.zeros((48, 80, 3), dtype=np.uint8)
    image[:, :, 1] = 120
    ok, buffer = cv2.imencode(".jpg", image)
    assert ok
    return buffer.tobytes()


class InspectionReportTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "cams"
        self.task = self.root / "2026.12.24.120000-死鸡巡检"
        self.task.mkdir(parents=True)
        (self.task / "task.json").write_text(json.dumps({
            "taskName": "死鸡巡检", "taskRunId": "inspection_1", "capability": "dead_chicken_bottom",
            "saveStrategy": "group", "startedAt": "2026-12-24T12:00:00+08:00",
            "finishedAt": "2026-12-24T12:05:00+08:00",
            "model": {"displayName": "死鸡检测-下视角", "conf": 0.7, "imgsz": 640},
            "cageGate": {"camera": "cam05", "centerRange": [0.25, 0.75], "minScore": 0.7},
        }, ensure_ascii=False), encoding="utf-8")
        event_dir = self.task / "events" / "20261224-120100_cam01"
        event_dir.mkdir(parents=True)
        for name in ("cam01_result.jpg", "cam02_result.jpg", "cam05_result.jpg"):
            (event_dir / name).write_bytes(_jpeg_bytes())
        (event_dir / "event.json").write_text(json.dumps({
            "eventId": "20261224-120100_cam01", "time": "2026-12-24T12:01:00+08:00",
            "layer": "L1", "layerLabel": "第1层",
            "triggerCameras": ["cam01"], "savedCameras": ["cam01", "cam02", "cam05"],
            "missingCameras": {"cam02": "no_frame"},
            "images": {"cam01": "cam01_result.jpg", "cam02": "cam02_result.jpg", "cam05": "cam05_result.jpg"},
            "detections": {"cam01": [{"label": "dead-bottom", "confidence": 0.82, "bbox_xyxy": [1, 2, 3, 4]}]},
            "views": {"lower": "cam01", "upper": "cam02", "cage": "cam05"},
            "cageNumber": 10, "cageNumberSource": "ocr_centered", "mergedHits": 3,
            "rowNo": 7, "rowStatus": "ok", "rowFromCard": 6, "rowToCard": 1,
            "rowMissionId": "mission-1", "rowMissionStepNumber": 3,
            "rowCapturedAtUtc": "2026-12-24T04:01:00.000Z",
            "rowSampledAtUtc": "2026-12-24T04:01:00.120Z", "rowSampledOffsetMs": 120,
        }, ensure_ascii=False), encoding="utf-8")
        for cam, total, positive in (("cam01", 30, 5), ("cam05", 12, 2)):
            cam_dir = self.task / cam
            cam_dir.mkdir(parents=True)
            records = [{"detections": [{"label": "dead-bottom"}]}] * positive + [{"detections": []}] * (total - positive)
            (cam_dir / "inspection.json").write_text(json.dumps({
                "metadata": {"task_run_id": "inspection_1"}, "records_total": total, "records": records,
            }), encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def test_list_tasks(self):
        items = report.list_tasks(self.root)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["folder"], self.task.name)
        self.assertEqual(items[0]["events"], 1)

    def test_build_report_generates_pdf_and_json(self):
        payload = report.build_report(self.task)
        self.assertEqual(payload["summary"]["events"], 1)
        self.assertEqual(payload["summary"]["eventsWithRow"], 1)
        self.assertEqual(payload["summary"]["pendingRows"], 0)
        self.assertEqual(payload["summary"]["rows"], [7])
        self.assertEqual(payload["summary"]["missing"], 1)
        self.assertEqual(payload["summary"]["pending"], 0)
        self.assertEqual(payload["summary"]["byLayer"]["L1"], 1)
        self.assertTrue(payload["generatedAt"])
        self.assertEqual(payload["cameraStats"]["cam01"]["processed"], 30)
        self.assertEqual(payload["cameraStats"]["cam01"]["detected"], 5)
        self.assertEqual(payload["cameraStats"]["cam02"]["missing"], 1)
        event = payload["events"][0]
        self.assertEqual(event["boxCount"], 1)
        self.assertEqual(event["rowLabel"], "第7排")
        self.assertAlmostEqual(event["maxScore"], 0.82, places=2)
        self.assertEqual(event["views"]["upper"], "cam02")

        pdf = self.task / "report" / "report.pdf"
        self.assertTrue(pdf.is_file())
        raw = pdf.read_bytes()
        self.assertTrue(raw.startswith(b"%PDF"))
        self.assertGreater(len(raw), 1000)
        self.assertTrue((self.task / "report" / "report.json").is_file())

    def test_update_cage_and_regenerate(self):
        report.build_report(self.task)
        report.update_event_cage(self.task, "20261224-120100_cam01", "42")
        payload = report.build_report(self.task)
        self.assertEqual(str(payload["events"][0]["cageNumber"]), "42")
        self.assertEqual(payload["events"][0]["cageNumberSource"], "manual")
        self.assertEqual(payload["events"][0]["rowNo"], 7, "人工校正笼号不应覆盖底盘排号")
        self.assertGreater((self.task / "report" / "report.pdf").stat().st_size, 1000)

    def test_revision_conflict_and_report_retry(self):
        from unittest.mock import patch
        event_id = "20261224-120100_cam01"
        with patch.object(report, "_write_pdf", side_effect=OSError("full")):
            saved = report.correct_and_report(self.task, event_id, "0", 0, operator="test")
        self.assertTrue(saved["reportPending"])
        self.assertTrue((self.task / "report" / ".pending").exists())
        with self.assertRaises(report.CageConflict):
            report.correct_and_report(self.task, event_id, "21", 0)
        payload = report.build_report(self.task)
        self.assertFalse((self.task / "report" / ".pending").exists())
        self.assertEqual(payload["events"][0]["cageNumber"], "0")
        self.assertEqual(payload["summary"]["manual"], 1)
        saved = report.correct_and_report(self.task, event_id, "", 1)
        self.assertEqual(saved["summary"]["pending"], 1)
        self.assertEqual(saved["event"]["corrections"][0]["before"], 10)
        self.assertEqual(saved["event"]["revision"], 2)

    def test_parallel_corrections_have_one_winner(self):
        from concurrent.futures import ThreadPoolExecutor

        def submit(value):
            try:
                report.correct_and_report(self.task, "20261224-120100_cam01", value, 0)
                return True
            except report.CageConflict:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(submit, ["9", "12"])), 1)
        self.assertEqual(report.list_events(self.task)[0]["revision"], 1)

    def test_resolve_rejects_traversal(self):
        with self.assertRaises(ValueError):
            report.resolve_task_folder(self.root, "../etc")


if __name__ == "__main__":
    unittest.main()
