import pytest

import json
import tempfile
import unittest
from pathlib import Path

import cv2
import numpy as np

pytestmark = pytest.mark.no_database

from app.robot_core.inspection.cage_evidence import CageEvidenceWriter, layer_of
from app.robot_core.inspection.group_evidence import GroupSaveSettings


def _image(value):
    image = np.zeros((72, 128, 3), dtype=np.uint8)
    image[:, :] = value
    return image


RULES = {
    "cam01": ["cam01", "cam02", "cam05"],
    "cam03": ["cam03", "cam04", "cam05"],
    "cam05": ["cam05", "cam06"],
    "cam07": ["cam05", "cam07", "cam08"],
}


class CageEvidenceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "task"
        self.root.mkdir(parents=True)
        self.now = [100.0]

    def tearDown(self):
        self.temp.cleanup()

    def _writer(self, **kwargs):
        return CageEvidenceWriter(
            self.root, [f"cam0{i}" for i in range(1, 9)],
            GroupSaveSettings(debounce_frames=1, cooldown_seconds=0),
            group_rules=RULES, trigger_classes=["dead-bottom"], cage_camera="cam05",
            merge_gap_seconds=7.36, task_run_id="run-1", capability="dead_chicken_bottom",
            clock=lambda: self.now[0], **kwargs)

    def _observe_tick(self, writer, tick):
        for cam in ("cam01", "cam02", "cam05"):
            value = 50 if cam == "cam01" else (100 if cam == "cam02" else 150)
            writer.observe(cam, _image(value), {}, tick)

    def test_layer_mapping(self):
        self.assertEqual(layer_of("cam01"), "L1")
        self.assertEqual(layer_of("cam02"), "L1")
        self.assertEqual(layer_of("cam03"), "L2")
        self.assertEqual(layer_of("cam05"), "L3")
        self.assertEqual(layer_of("cam07"), "L4")
        self.assertEqual(layer_of("cam08"), "L4")

    def test_merges_same_layer_and_cage_and_keeps_best_frame(self):
        writer = self._writer()
        det_low = [{"label": "dead-bottom", "confidence": 0.72, "bbox_xyxy": [10, 10, 40, 40]}]
        det_high = [{"label": "dead-bottom", "confidence": 0.88, "bbox_xyxy": [20, 12, 60, 48]}]
        cage = {"number": 10, "centerX": 0.5, "score": 0.8}

        self._observe_tick(writer, 1)
        writer.record_hit("cam01", det_low, cage, now=self.now[0])
        self.now[0] += 2.0
        self._observe_tick(writer, 2)
        writer.record_hit("cam01", det_high, cage, now=self.now[0])
        created = writer.flush_expired(now=self.now[0] + 1.0)
        self.assertEqual(created, [])  # 仍在合并窗口内
        self.now[0] += 8.0
        created = writer.flush_expired(now=self.now[0])
        self.assertEqual(len(created), 1)
        event_json = json.loads((self.root / "events" / created[0] / "event.json").read_text(encoding="utf-8"))
        self.assertEqual(event_json["missingCameras"], {}, "合并窗口结束后不应误判快照过期")

        event_dir = self.root / "events" / created[0]
        event = json.loads((event_dir / "event.json").read_text(encoding="utf-8"))
        self.assertEqual(event["layer"], "L1")
        self.assertEqual(event["layerLabel"], "第1层")
        self.assertEqual(event["cageNumber"], 10)
        self.assertEqual(event["cageNumberSource"], "ocr_centered")
        self.assertEqual(event["mergedHits"], 2)
        self.assertEqual(event["views"], {"lower": "cam01", "upper": "cam02", "cage": "cam05"})
        self.assertEqual(event["savedCameras"], ["cam01", "cam02", "cam05"])
        self.assertEqual(event["detections"]["cam01"][0]["confidence"], 0.88)
        self.assertEqual(event["images"], {"cam01": "cam01_result.jpg", "cam02": "cam02_result.jpg",
                                           "cam05": "cam05_result.jpg"})
        # 触发相机图带框（与纯色原图不同字节）；上视角/编号图为原图
        cam01 = cv2.imread(str(event_dir / "cam01_result.jpg"))
        cam02 = cv2.imread(str(event_dir / "cam02_result.jpg"))
        self.assertGreater(int(cam01.max()) - int(cam01.min()), int(cam02.max()) - int(cam02.min()))

    def test_other_layer_creates_second_event_and_close_flushes(self):
        writer = self._writer()
        cage = {"number": 42, "centerX": 0.52, "score": 0.77}
        det = [{"label": "dead-bottom", "confidence": 0.9, "bbox_xyxy": [1, 1, 30, 30]}]
        for cam in ("cam01", "cam02", "cam03", "cam04", "cam05"):
            writer.observe(cam, _image(80), {}, 1)
        writer.record_hit("cam01", det, cage, now=self.now[0])
        writer.record_hit("cam03", det, cage, now=self.now[0])
        created = writer.close()
        del created  # close 不返回事件列表
        events_dir = self.root / "events"
        dirs = sorted(p for p in events_dir.iterdir() if p.is_dir() and not p.name.startswith("."))
        self.assertEqual(len(dirs), 2)
        layers = sorted(json.loads((d / "event.json").read_text(encoding="utf-8"))["layer"] for d in dirs)
        self.assertEqual(layers, ["L1", "L2"])
        self.assertEqual(writer.stats["eventsSaved"], 2)

    def test_index_written(self):
        writer = self._writer()
        writer.observe("cam01", _image(60), {}, 1)
        writer.observe("cam02", _image(70), {}, 1)
        writer.observe("cam05", _image(80), {}, 1)
        writer.record_hit("cam01", [{"label": "dead-bottom", "confidence": 0.75}],
                          {"number": 3, "centerX": 0.5, "score": 0.71}, now=self.now[0])
        writer.close()
        index = json.loads((self.root / "events" / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(len(index), 1)
        self.assertEqual(index[0]["cageNumber"], 3)
        self.assertEqual(index[0]["layer"], "L1")


    def test_chassis_fields_and_stop_receipt(self):
        writer = self._writer()
        self._observe_tick(writer, 1)
        det = [{"label": "dead-bottom", "confidence": 0.81, "bbox_xyxy": [10, 10, 40, 40]}]
        cage = {"number": 8, "centerX": 0.51, "score": 0.83}
        chassis = {"status": "ok", "rowNo": 7, "kind": "aisle", "missionId": "m-1"}
        created = writer.record_hit(
            "cam01", det, cage, now=self.now[0], method="多帧识别",
            selected_score=0.81, chassis=chassis, cage_id="row7-cage08",
            chassis_stop={"status": "pending", "eventId": "vision-1"})
        self.assertTrue(created)
        self.now[0] += 8.0
        ids = writer.flush_expired(now=self.now[0])
        self.assertEqual(len(ids), 1)
        event_path = self.root / "events" / ids[0] / "event.json"
        event = json.loads(event_path.read_text(encoding="utf-8"))
        self.assertEqual(event["cageId"], "row7-cage08")
        self.assertEqual(event["anomalyType"], "疑似死鸡")
        self.assertEqual(event["chassis"]["rowNo"], 7)
        self.assertEqual(event["chassisStop"]["status"], "pending")
        writer.note_stop_result("vision-1", {"status": "accepted", "attempts": 1})
        updated = json.loads(event_path.read_text(encoding="utf-8"))
        self.assertEqual(updated["chassisStop"]["status"], "accepted")
        self.assertEqual(updated["chassisStop"]["attempts"], 1)


if __name__ == "__main__":
    unittest.main()
