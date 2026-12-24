"""成组保存 writer 单元测试：规则、并集、缺失与事件目录。"""
import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

from app.robot_core.inspection.group_evidence import GroupEvidenceWriter, GroupSaveSettings

GROUP_RULES = {
    "cam01": ["cam01", "cam02", "cam05"],
    "cam02": ["cam01", "cam02", "cam05"],
    "cam03": ["cam03", "cam04", "cam05"],
    "cam04": ["cam03", "cam04", "cam05"],
    "cam05": ["cam05", "cam06"],
    "cam06": ["cam05", "cam06"],
    "cam07": ["cam05", "cam07", "cam08"],
    "cam08": ["cam05", "cam07", "cam08"],
}


def _image():
    return np.zeros((360, 640, 3), dtype=np.uint8)


def _det(label="dead_top", conf=0.9):
    return {"class_id": 0, "label": label, "confidence": conf, "bbox_xyxy": [10, 10, 60, 60]}


class GroupEvidenceWriterTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "task"
        self.root.mkdir(parents=True)
        self.settings = GroupSaveSettings(debounce_frames=1, cooldown_seconds=0.0, max_snapshot_age=5.0)
        self.writer = GroupEvidenceWriter(
            self.root, [f"cam0{i}" for i in range(1, 9)], self.settings,
            group_rules=GROUP_RULES, trigger_classes=["dead_top", "dead_bottom"],
            task_run_id="run-1", robot_id="robot-1", capability="dead_chicken_yolo",
        )

    def tearDown(self):
        self.writer.close()
        self.temp.cleanup()

    def test_empty_detections_do_not_create_event(self):
        self.writer.process([("cam01", _image(), {"detections": []}, 1)])
        self.assertEqual(self.writer.stats["eventsSaved"], 0)
        self.assertFalse((self.root / "events").exists())

    def test_cam02_triggers_group_01_02_05(self):
        self.writer.process([("cam02", _image(), {"detections": [_det()]}, 7)])
        events = list((self.root / "events").iterdir())
        event_dirs = [p for p in events if p.is_dir() and not p.name.startswith(".")]
        self.assertEqual(len(event_dirs), 1)
        event = json.loads((event_dirs[0] / "event.json").read_text(encoding="utf-8"))
        self.assertEqual(event["triggerCameras"], ["cam02"])
        self.assertEqual(sorted(event["savedCameras"]), ["cam01", "cam02", "cam05"])
        # 没有预存的 cam01/cam05 帧：应记入 missingCameras，但触发相机自己出图
        self.assertIn("cam01", event["missingCameras"])
        self.assertIn("cam05", event["missingCameras"])
        self.assertIn("cam02", event["images"])
        self.assertTrue((event_dirs[0] / "cam02_result.jpg").is_file())
        index = json.loads((self.root / "events" / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(len(index), 1)
        self.assertEqual(index[0]["eventId"], event["eventId"])

    def test_partner_snapshot_used_for_group(self):
        # 先 observe 其他两路，再触发 cam03 → 应保存 03/04/05 三张
        for cam, frame_id in (("cam04", 4), ("cam05", 5)):
            self.writer.observe(cam, _image(), {"detections": []}, frame_id)
        self.writer.process([("cam03", _image(), {"detections": [_det()]}, 6)])
        event_dir = next(p for p in (self.root / "events").iterdir() if p.is_dir())
        event = json.loads((event_dir / "event.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(event["savedCameras"]), ["cam03", "cam04", "cam05"])
        self.assertEqual(event["missingCameras"], {})
        for cam in ("cam03", "cam04", "cam05"):
            self.assertTrue((event_dir / f"{cam}_result.jpg").is_file())

    def test_trigger_class_filter(self):
        self.writer.process([("cam08", _image(), {"detections": [_det("dead_bottom")]}, 1)])
        # dead_bottom 也在 trigger_classes 中 → 应触发
        self.assertEqual(self.writer.stats["eventsSaved"], 1)

    def test_debounce_frames(self):
        writer = GroupEvidenceWriter(
            self.root, ["cam01", "cam02", "cam05"], GroupSaveSettings(debounce_frames=2, cooldown_seconds=0),
            group_rules=GROUP_RULES, task_run_id="r", capability="dead_chicken_yolo")
        writer.process([("cam01", _image(), {"detections": [_det()]}, 1)])
        self.assertEqual(writer.stats["eventsSaved"], 0)
        writer.process([("cam01", _image(), {"detections": [_det()]}, 2)])
        self.assertEqual(writer.stats["eventsSaved"], 1)
        writer.close()

    def test_trusted_cameras_restrict_trigger(self):
        writer = GroupEvidenceWriter(
            self.root, ["cam01", "cam02", "cam05"], GroupSaveSettings(debounce_frames=1, cooldown_seconds=0),
            group_rules=GROUP_RULES, trusted_cameras=["cam01"], task_run_id="r", capability="dead_chicken_yolo")
        writer.process([("cam02", _image(), {"detections": [_det()]}, 1)])
        self.assertEqual(writer.stats["eventsSaved"], 0)
        writer.process([("cam01", _image(), {"detections": [_det()]}, 1)])
        self.assertEqual(writer.stats["eventsSaved"], 1)
        writer.close()


if __name__ == "__main__":
    unittest.main()


class SplitPairedDetectionsTest(unittest.TestCase):
    def test_split_by_center_and_shift_right_half(self):
        from app.robot_core.processes.inspection_engine import split_paired_detections

        dets = [
            {"label": "dead_top", "confidence": 0.9, "bbox_xyxy": [100, 10, 200, 100]},
            {"label": "dead_bottom", "confidence": 0.8, "bbox_xyxy": [1400, 20, 1600, 120]},
        ]
        left, right = split_paired_detections(dets, 1280, 1280, 720)
        self.assertEqual(len(left), 1)
        self.assertEqual(left[0]["label"], "dead_top")
        self.assertEqual(left[0]["bbox_xyxy"], [100.0, 10.0, 200.0, 100.0])
        self.assertEqual(len(right), 1)
        self.assertEqual(right[0]["label"], "dead_bottom")
        self.assertEqual(right[0]["bbox_xyxy"], [120.0, 20.0, 320.0, 120.0])
