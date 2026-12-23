"""预览抓帧不落库：/cam/stream 的 persist=False 走覆盖写，不产生历史文件。"""
import tempfile
import unittest
from pathlib import Path

from app.robot_core.contracts import CaptureRequest
from app.robot_core.sensing.service import SensorService
from app.robot_core.storage import MediaStore


class PreviewCaptureTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.media = MediaStore(self.root / "media", None, "robot-test")

    def tearDown(self):
        self.temp.cleanup()

    def test_save_preview_overwrites_single_file(self):
        first = self.media.save_preview(b"one", device_id="camera")
        second = self.media.save_preview(b"two", device_id="camera")
        self.assertEqual(first["uri"], second["uri"])
        files = list((self.root / "media" / "preview").iterdir())
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].read_bytes(), b"two")

    def test_sensor_service_persist_false_skips_media_library(self):
        service = SensorService(self.media, {"camera": lambda request: b"jpeg"})
        request = CaptureRequest("preview-live", "preview", "camera", "image", parameters={"persist": False})
        asset = service.capture(request)
        self.assertEqual(asset["asset_id"], "preview-camera")
        self.assertFalse((self.root / "media" / "image").exists())
        self.assertTrue((self.root / "media" / "preview" / "camera.jpg").is_file())

    def test_sensor_service_persist_default_keeps_saving(self):
        service = SensorService(self.media, {"camera": lambda request: b"jpeg"})
        request = CaptureRequest("run-1", "snap", "camera", "image")
        asset = service.capture(request)
        self.assertTrue(asset["asset_id"].startswith("asset"))
        self.assertTrue((self.root / "media" / "image").exists())


if __name__ == "__main__":
    unittest.main()


class ReadLatestTest(unittest.TestCase):
    def test_read_latest_drains_buffered_frames(self):
        import time as _time
        from app.robot_core.sensing.stream import OpenCVStreamReader

        class FakeCapture:
            def __init__(self):
                self.n = 0

            def read(self):
                _time.sleep(0.01)
                self.n += 1
                return True, self.n

            def isOpened(self):
                return True

        reader = OpenCVStreamReader.__new__(OpenCVStreamReader)
        reader._cv2 = object()
        reader._capture = FakeCapture()
        reader._open = lambda cv2: None
        frame = reader.read_latest(budget=0.05)
        # 抽干缓冲：最后一次 read 的帧号 > 1
        self.assertGreater(frame, 1)
