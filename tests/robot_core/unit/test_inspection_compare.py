import json
import tempfile
import unittest
from pathlib import Path

from app.services import inspection_compare


def _write_task(root: Path, name: str, capability: str, events: list[dict], camera_records: dict | None = None):
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "task.json").write_text(json.dumps({
        "taskRunId": f"run-{name}",
        "taskName": name,
        "capability": capability,
        "model": {"displayName": capability, "conf": 0.3, "sha256": "abc1234567890"},
        "startedAt": "2026-12-24T10:00:00+0800",
        "finishedAt": "2026-12-24T10:05:00+0800",
    }, ensure_ascii=False), encoding="utf-8")
    for event in events:
        event_dir = directory / "events" / event["eventId"]
        event_dir.mkdir(parents=True, exist_ok=True)
        for filename in (event.get("images") or {}).values():
            (event_dir / filename).write_bytes(b"\xff\xd8\xff\xd9")
        (event_dir / "event.json").write_text(json.dumps(event, ensure_ascii=False), encoding="utf-8")
    for cam, payload in (camera_records or {}).items():
        cam_dir = directory / cam
        cam_dir.mkdir(parents=True, exist_ok=True)
        (cam_dir / "inspection.json").write_text(json.dumps(payload), encoding="utf-8")


def _event(event_id, triggers, saved, detections, cage=None):
    return {
        "eventId": event_id,
        "time": "2026-12-24T10:01:00+08:00",
        "triggerCameras": triggers,
        "savedCameras": saved,
        "missingCameras": {},
        "images": {cam: f"{cam}_result.jpg" for cam in saved},
        "detections": detections,
        "cageNumber": cage,
        "cageNumberSource": "manual" if cage else None,
    }


class BuildComparisonTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.cams = self.base / "cams"
        self.cams.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def test_summarizes_two_tasks_and_writes_html(self):
        _write_task(self.cams, "taskA", "dead_chicken_yolo", [
            _event("e1", ["cam02"], ["cam02", "cam01", "cam05"],
                   {"cam02": [{"label": "dead_top", "confidence": 0.8}],
                    "cam05": [{"label": "dead_bottom", "confidence": 0.6}]}, cage="A-01"),
            _event("e2", ["cam06"], ["cam05", "cam06"],
                   {"cam06": [{"label": "dead_bottom", "confidence": 0.7}]}),
        ], camera_records={
            "cam02": {"records_total": 10, "records": [{"detections": [{}]}] * 2},
            "cam06": {"records_total": 10, "records": [{"detections": [{}]}] * 1},
        })
        _write_task(self.cams, "taskB", "dead_chicken_rtmdet", [
            _event("e1", ["cam02"], ["cam02", "cam01", "cam05"],
                   {"cam02": [{"label": "dead_top", "confidence": 0.9}]}, cage="A-01"),
            _event("e2", ["cam08"], ["cam05", "cam07", "cam08"],
                   {"cam08": [], "cam07": [{"label": "dead_top", "confidence": 0.5}]}),
        ])

        payload = inspection_compare.build_comparison(self.cams, "taskA", "taskB")
        task_a, task_b = payload["tasks"]

        self.assertEqual(task_a["events"], 2)
        self.assertEqual(task_b["events"], 2)
        self.assertEqual(task_a["classes"], {"dead_bottom": 2, "dead_top": 1})
        self.assertEqual(task_b["classes"], {"dead_top": 2})
        self.assertAlmostEqual(task_a["avgConfidence"], 0.7, places=2)
        self.assertEqual(task_a["cages"], ["A-01"])
        self.assertEqual(payload["cages"]["both"], ["A-01"])
        self.assertEqual(payload["cages"]["onlyB"], [])

        layers = {row["layer"]: row for row in payload["layers"]}
        self.assertEqual(layers["L1"]["a"]["events"], 1)       # cam02 触发
        # e1 里 cam05 也有检出（cam05 属 L3），所以 L3 事件为 2
        self.assertEqual(layers["L3"]["a"]["events"], 2)
        self.assertEqual(layers["L4"]["b"]["events"], 1)       # cam08 触发
        self.assertEqual(layers["L1"]["a"]["detections"], 1)
        self.assertEqual(layers["L3"]["a"]["detections"], 2)   # cam05 + cam06

        # 对比产物写在 data/reports/compare，不落进 data/cams
        output_dir = inspection_compare.comparison_output_dir(self.cams, "taskA", "taskB")
        self.assertTrue(str(output_dir.resolve()).startswith(str((self.base / "reports").resolve())))
        html_path = output_dir / "compare.html"
        self.assertTrue(html_path.is_file())
        html = html_path.read_text(encoding="utf-8")
        self.assertIn("双模型巡检对比", html)
        self.assertIn("taskA", html)
        self.assertIn("taskB", html)
        self.assertIn("dead_top", html)
        self.assertIn("/api/v1/inspections/tasks/taskA/events/e1/images/cam02_result.jpg", html)
        self.assertTrue((output_dir / "compare.json").is_file())

    def test_rejects_unknown_or_traversal_folder(self):
        with self.assertRaises(FileNotFoundError):
            inspection_compare.build_comparison(self.cams, "missing", "taskB")
        with self.assertRaises(ValueError):
            inspection_compare.resolve_task_folder(self.cams, "../etc")


class EventImageRouteTest(unittest.TestCase):
    def test_serves_only_jpg_inside_event_dir(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.api.endpoints import inspection as inspection_endpoint

        with tempfile.TemporaryDirectory() as temp:
            cams = Path(temp) / "cams"
            cams.mkdir()
            _write_task(cams, "taskA", "dead_chicken_yolo",
                        [_event("e1", ["cam02"], ["cam02", "cam01", "cam05"],
                                {"cam02": [{"label": "dead_top", "confidence": 0.8}]})])
            original = inspection_endpoint._cams_root
            inspection_endpoint._cams_root = lambda: cams
            app = FastAPI()
            app.include_router(inspection_endpoint.router, prefix="/api/v1")
            try:
                client = TestClient(app)
                ok = client.get("/api/v1/inspections/tasks/taskA/events/e1/images/cam02_result.jpg")
                self.assertEqual(ok.status_code, 200)
                self.assertEqual(ok.headers["content-type"], "image/jpeg")
                from app.common.exceptions import AppError
                with self.assertRaises(AppError):
                    inspection_endpoint.get_inspection_event_image("taskA", "e1", "other.jpg")
                with self.assertRaises(AppError):
                    inspection_endpoint.get_inspection_event_image("taskA", "e1", "..\\task.json")
            finally:
                inspection_endpoint._cams_root = original


if __name__ == "__main__":
    unittest.main()
