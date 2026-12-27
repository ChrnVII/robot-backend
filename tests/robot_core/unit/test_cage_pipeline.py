"""下视角死鸡 frames 管线：主码流检测、笼号居中门控、仅奇数 cam 推理、成组事件。"""
from types import SimpleNamespace

import pytest

from app.robot_core.processes import inspection_engine as engine
from tests.robot_core.unit.test_passthrough_pipeline import config_for, setup_streams

pytestmark = pytest.mark.no_database

CAGE_PROFILE = {
    "dead_chicken_bottom": {
        "capability": "dead_chicken_bottom",
        "profile": {
            "inference": "single",
            "save_strategy": "group",
            "detect_cameras": ["cam01", "cam03", "cam05"],
            "trigger_classes": ["dead-bottom"],
            "group_rules": {
                "cam01": ["cam01", "cam02", "cam05"],
                "cam03": ["cam03", "cam04", "cam05"],
                "cam05": ["cam05", "cam06"],
            },
            "cage_gate": {"camera": "cam05", "center_range": [0.25, 0.75], "min_score": 0.70},
            "target_center_range": [0.38, 0.62],
            "capture_fps": 5,
            "merge_gap_seconds": 7.36,
        },
    }
}


class CenteredRuntime:
    def __init__(self):
        self.calls = 0

    def predict(self, request):
        self.calls += 1
        assert request.context["image"].shape == (48, 64, 3)
        return SimpleNamespace(
            status="ok",
            result={"detections": [{"label": "dead-bottom", "confidence": 0.9,
                                    "bbox_xyxy": [20, 10, 44, 30]}]},
            model_id="dead_chicken_bottom", model_version="1", model_sha256="abc", latency_ms=1)


def test_cage_center_band_defaults_to_middle_half():
    from app.robot_core.inspection.cage_sync import is_centered

    assert is_centered(0.25)
    assert is_centered(0.75)
    assert not is_centered(0.249)
    assert not is_centered(0.751)


@pytest.fixture
def cage_config(tmp_path):
    config = config_for(tmp_path, count=6, capture_fps=5)
    config.values["models"] = CAGE_PROFILE
    return config


def test_centered_cage_runs_odd_cameras_and_saves_group(tmp_path, monkeypatch, cage_config):
    from app.robot_core.inspection.cage_sync import CageReading

    setup_streams(tmp_path, monkeypatch, decode_main=True)
    monkeypatch.setattr(engine, "recognize_cage_number",
                        lambda image, min_score=0.70: CageReading(10, 0.5, 0.8, (0, 10)))
    runtime = CenteredRuntime()
    cameras = ["cam01", "cam02", "cam03", "cam04", "cam05", "cam06"]
    result = engine.run(cage_config, mode="custom", camera_ids=cameras, capability="dead_chicken_bottom",
                        task_run_id="cage-1", duration_seconds=1.2,
                        output_directory=tmp_path / "result", pipeline="frames",
                        inference_runtime=runtime)
    assert result["state"] == "completed", result
    assert result["detection_stream"] == "main"
    assert result["cage"]["centered"] is True
    assert result["cage"]["number"] == 10
    # 偶数 cam 不推理：处理帧为 0 且标记 detect=False
    for cam in ("cam02", "cam04", "cam06"):
        assert result["camera_stats"][cam]["detect"] is False
        assert result["camera_stats"][cam]["processed"] == 0
    for cam in ("cam01", "cam03", "cam05"):
        assert result["camera_stats"][cam]["detect"] is True
        assert result["camera_stats"][cam]["processed"] == 2
    # 只有奇数 cam 送到模型
    assert runtime.calls == 6
    events_root = tmp_path / "result" / "events"
    dirs = sorted(p for p in events_root.iterdir() if p.is_dir() and not p.name.startswith("."))
    assert dirs, "应生成成组事件"
    assert not list((tmp_path / "result").glob("cam*/video.mkv"))
    import json
    for event_dir in dirs:
        event = json.loads((event_dir / "event.json").read_text(encoding="utf-8"))
        assert event["cageNumber"] == 10
        assert event["cageNumberSource"] == "ocr_centered"
        trigger = event["triggerCameras"][0]
        assert trigger in {"cam01", "cam03", "cam05"}
        assert set(event["savedCameras"]) <= set(cameras)
        assert "cam05" in event["savedCameras"]
        assert event["views"]["lower"] == trigger
        assert event["views"]["cage"] == "cam05"
        if trigger != "cam05":
            assert event["views"]["upper"] is not None
        for camera_id, filename in event["images"].items():
            assert (event_dir / filename).is_file()
            if camera_id not in event["detections"]:
                assert camera_id not in event["detections"]


def test_gate_closed_skips_inference(tmp_path, monkeypatch, cage_config):
    setup_streams(tmp_path, monkeypatch, decode_main=True)
    monkeypatch.setattr(engine, "recognize_cage_number", lambda image, min_score=0.70: None)
    runtime = CenteredRuntime()
    cameras = ["cam01", "cam02", "cam03", "cam04", "cam05", "cam06"]
    result = engine.run(cage_config, mode="custom", camera_ids=cameras, capability="dead_chicken_bottom",
                        task_run_id="cage-2", duration_seconds=0.8,
                        output_directory=tmp_path / "result", pipeline="frames",
                        inference_runtime=runtime)
    assert result["state"] == "completed", result
    assert runtime.calls == 0
    assert result["cage"]["centered"] is False
    assert not (tmp_path / "result" / "events").exists()
