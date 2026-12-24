"""巡检报告生成单元测试：事件、图片内嵌、相机统计、缺失说明、生成时间。"""
import base64
import json
import tempfile
import unittest
from pathlib import Path

from app.services import inspection_report as report


def _jpeg_bytes():
    return b"\xff\xd8\xff\xe0" + b"0" * 32 + b"\xff\xd9"


class InspectionReportTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "cams"
        self.task = self.root / "2026.12.24.120000-死鸡巡检"
        self.task.mkdir(parents=True)
        (self.task / "task.json").write_text(json.dumps({
            "taskName": "死鸡巡检", "taskRunId": "inspection_1", "capability": "dead_chicken_yolo",
            "saveStrategy": "group", "startedAt": "2026-12-24T12:00:00+08:00",
            "finishedAt": "2026-12-24T12:05:00+08:00",
        }, ensure_ascii=False), encoding="utf-8")
        event_dir = self.task / "events" / "20261224-120100_cam02"
        event_dir.mkdir(parents=True)
        (event_dir / "cam02_result.jpg").write_bytes(_jpeg_bytes())
        (event_dir / "cam05_result.jpg").write_bytes(_jpeg_bytes())
        (event_dir / "event.json").write_text(json.dumps({
            "eventId": "20261224-120100_cam02", "time": "2026-12-24T12:01:00+08:00",
            "triggerCameras": ["cam02"], "savedCameras": ["cam02", "cam01", "cam05"],
            "missingCameras": {"cam01": "no_frame"},
            "images": {"cam02": "cam02_result.jpg", "cam05": "cam05_result.jpg"},
            "detections": {"cam02": [{"label": "dead_top", "confidence": 0.82, "bbox_xyxy": [1, 2, 3, 4]}]},
            "cageNumber": "3排2笼",
        }, ensure_ascii=False), encoding="utf-8")
        for cam, total, positive in (("cam02", 30, 5), ("cam05", 30, 2)):
            cam_dir = self.task / cam
            cam_dir.mkdir(parents=True)
            records = [{"detections": [{"label": "dead_top"}]}] * positive + [{"detections": []}] * (total - positive)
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

    def test_build_report_contains_required_sections(self):
        payload = report.build_report(self.task, ocr=False)
        self.assertEqual(payload["summary"]["events"], 1)
        self.assertEqual(payload["summary"]["missing"], 1)
        self.assertTrue(payload["generatedAt"])
        self.assertEqual(payload["cameraStats"]["cam02"]["processed"], 30)
        self.assertEqual(payload["cameraStats"]["cam02"]["detected"], 5)
        self.assertEqual(payload["cameraStats"]["cam01"]["missing"], 1)
        html = (self.task / "report" / "report.html").read_text(encoding="utf-8")
        self.assertIn("巡检报告", html)
        self.assertIn("3排2笼", html)
        self.assertIn("每路相机统计", html)
        self.assertIn("缺失说明", html)
        self.assertIn("报告生成时间", html)
        self.assertIn("data:image/jpeg;base64," + base64.b64encode(_jpeg_bytes()).decode(), html)
        self.assertTrue((self.task / "report" / "report.json").is_file())

    def test_update_cage_and_regenerate(self):
        report.build_report(self.task, ocr=False)
        report.update_event_cage(self.task, "20261224-120100_cam02", "5排1笼")
        payload = report.build_report(self.task, ocr=False)
        self.assertEqual(payload["events"][0]["cageNumber"], "5排1笼")
        html = (self.task / "report" / "report.html").read_text(encoding="utf-8")
        self.assertIn("5排1笼", html)

    def test_resolve_rejects_traversal(self):
        with self.assertRaises(ValueError):
            report.resolve_task_folder(self.root, "../etc")


if __name__ == "__main__":
    unittest.main()
