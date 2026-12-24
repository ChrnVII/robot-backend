import unittest

import numpy as np

from app.robot_core.inference.rtmdet import RtmdetOnnxAdapter


def _adapter(conf=0.30, iou=0.65, max_det=300):
    adapter = object.__new__(RtmdetOnnxAdapter)
    adapter.conf, adapter.iou, adapter.max_det = conf, iou, max_det
    adapter.imgsz = (1280, 640)
    adapter.labels = {0: "dead_top", 1: "dead_bottom"}
    adapter.names = dict(adapter.labels)
    return adapter


class RtmdetDecodeTest(unittest.TestCase):
    def test_raw_output_conf_filter_and_class_wise_nms(self):
        adapter = _adapter()
        boxes = np.array([[
            [100.0, 100.0, 200.0, 200.0],   # dead_top 0.9 -> 保留
            [102.0, 102.0, 202.0, 202.0],   # dead_top 0.8 -> 同类别重叠被抑制
            [100.0, 100.0, 200.0, 200.0],   # dead_bottom 0.85 -> 不同类别，保留
            [500.0, 300.0, 560.0, 360.0],   # 分数 0.1 -> 低于阈值丢弃
        ]], dtype=np.float32)
        scores = np.array([[
            [0.9, 0.05],
            [0.8, 0.05],
            [0.05, 0.85],
            [0.1, 0.1],
        ]], dtype=np.float32)

        rows, labels = adapter._decode([boxes, scores])
        self.assertEqual(len(rows), 2)
        self.assertEqual(labels, [0, 1])
        self.assertAlmostEqual(float(rows[0][1]), 0.9, places=5)
        self.assertAlmostEqual(float(rows[1][1]), 0.85, places=5)
        self.assertEqual(list(rows[0][0][:2]), [100.0, 100.0])

    def test_max_det_caps_results(self):
        adapter = _adapter(max_det=2)
        boxes = np.array([[[i * 20.0, 0.0, i * 20.0 + 10, 10.0] for i in range(5)]], dtype=np.float32)
        scores = np.array([[[0.9, 0.1], [0.8, 0.1], [0.7, 0.1], [0.6, 0.1], [0.5, 0.1]]], dtype=np.float32)
        rows, _ = adapter._decode([boxes, scores])
        self.assertEqual(len(rows), 2)

    def test_preprocess_keeps_bgr_and_pads_114(self):
        adapter = _adapter()
        # 与现场一致 2560x720（缩放 0.5 → 1280x360，下方补 114 到 640）
        image = np.zeros((720, 2560, 3), dtype=np.uint8)
        image[:, :, 0] = 200  # B
        image[:, :, 1] = 100  # G
        image[:, :, 2] = 50   # R
        blob, meta = adapter._preprocess(image)
        self.assertEqual(blob.shape, (1, 3, 640, 1280))
        self.assertEqual(blob.dtype, np.float32)
        self.assertAlmostEqual(meta["scale"], 0.5, places=5)
        # 左上区域（resized 1280x360 内）保持 BGR：通道 0=200，通道 2=50
        self.assertAlmostEqual(float(blob[0, 0, 0, 0]), 200.0, places=3)
        self.assertAlmostEqual(float(blob[0, 2, 0, 0]), 50.0, places=3)
        # 下方 padding 区域为 114
        self.assertAlmostEqual(float(blob[0, 0, 600, 0]), 114.0, places=3)


if __name__ == "__main__":
    unittest.main()
