"""巡检报告生成单元测试：PDF 产物、事件、相机统计、缺失说明、笼号手改。"""
import pytest

import json
import tempfile
import unittest
from pathlib import Path

import cv2
import numpy as np

pytestmark = pytest.mark.no_database

from app.services import inspection_report as report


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
            "cageGate": {"camera": "cam05", "centerRange": [0.38, 0.62], "minScore": 0.7},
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
        self.assertEqual(payload["summary"]["missing"], 1)
        self.assertEqual(payload["summary"]["pending"], 0)
        self.assertEqual(payload["summary"]["byLayer"]["L1"], 1)
        self.assertTrue(payload["generatedAt"])
        self.assertEqual(payload["cameraStats"]["cam01"]["processed"], 30)
        self.assertEqual(payload["cameraStats"]["cam01"]["detected"], 5)
        self.assertEqual(payload["cameraStats"]["cam02"]["missing"], 1)
        event = payload["events"][0]
        self.assertEqual(event["boxCount"], 1)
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
        self.assertGreater((self.task / "report" / "report.pdf").stat().st_size, 1000)

    def test_sorted_events_and_internal_links(self):
        base = self.task / "events" / "20261224-120100_cam01"
        original = json.loads((base / "event.json").read_text(encoding="utf-8"))
        extras = [
            ("b_l1_pending", "L1", "cam01", "cam02", None, "2026-12-24T12:03:00+08:00", {"status": "unverified"}),
            ("c_l2", "L2", "cam03", "cam04", 3, "2026-12-24T12:02:00+08:00", {"status": "ok", "rowNo": 7}),
        ]
        for name, layer, cam, upper, cage, time, chassis in extras:
            directory = self.task / "events" / name
            directory.mkdir()
            for camera in (cam, upper, "cam05"):
                (directory / f"{camera}_result.jpg").write_bytes(_jpeg_bytes())
            event = dict(
                original, eventId=name, layer=layer,
                layerLabel={"L1": "第1层", "L2": "第2层"}[layer],
                triggerCameras=[cam], savedCameras=[cam, upper, "cam05"],
                images={cam: f"{cam}_result.jpg", upper: f"{upper}_result.jpg", "cam05": "cam05_result.jpg"},
                detections={cam: [{"label": "dead-bottom", "confidence": 0.8}]},
                views={"lower": cam, "upper": upper, "cage": "cam05"},
                cageNumber=cage, time=time, chassis=chassis,
                method="待核实" if cage is None else "多帧识别")
            (directory / "event.json").write_text(json.dumps(event, ensure_ascii=False), encoding="utf-8")
        payload = report.build_report(self.task)
        self.assertEqual([e["layer"] for e in payload["events"]], ["L1", "L1", "L2"])
        self.assertEqual([e["cageNumber"] for e in payload["events"]], [10, None, 3])
        raw = (self.task / "report" / "report.pdf").read_bytes()
        self.assertIn(b"/Link", raw)

    def test_resolve_rejects_traversal(self):
        with self.assertRaises(ValueError):
            report.resolve_task_folder(self.root, "../etc")


if __name__ == "__main__":
    unittest.main()
