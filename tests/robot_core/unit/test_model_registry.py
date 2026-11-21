"""多模型装配与任务级能力名：加模型不该改代码，选错能力要当场报错。"""
from __future__ import annotations

import hashlib

import pytest

from app.robot_core.common.config import PlatformConfig
from app.robot_core.inference import (
    TestModelAdapter, build_configured_adapters, default_capability, model_catalog,
)
from app.robot_core.inspection.service import InspectionService
from app.robot_core.processes.inspection_engine import _require_capability

pytestmark = pytest.mark.no_database


def _artifact(tmp_path, name: str, payload: bytes = b"weights") -> tuple[str, str]:
    path = tmp_path / "models" / name / "weights" / "best.pt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return str(path.relative_to(tmp_path)), hashlib.sha256(payload).hexdigest()


def _config(tmp_path, models: dict, *, allow_test: bool = False) -> PlatformConfig:
    return PlatformConfig(tmp_path / "config.yaml", {
        "models": {"allow_test_adapter": allow_test, **models},
        "storage": {"media_root": str(tmp_path / "media")},
    })


def _model(path: str, sha: str, **extra) -> dict:
    return {"enabled": True, "path": path, "sha256": sha.upper(), **extra}


def test_every_enabled_model_is_assembled(tmp_path):
    heat_path, heat_sha = _artifact(tmp_path, "hs_detect", b"heat-v1")
    head_path, head_sha = _artifact(tmp_path, "chicken_head", b"head-v1")
    config = _config(tmp_path, {
        "heat_stress": _model(heat_path, heat_sha, display_name="热应激检测"),
        "chicken_head": _model(head_path, head_sha, capability="chicken_head_detection",
                               display_name="鸡头检测", conf=0.3, labels={0: "head"}),
        "default_capability": "chicken_head_detection",
    })

    adapters = build_configured_adapters(config)

    assert set(adapters) == {"heat_stress_detection", "chicken_head_detection"}
    head = adapters["chicken_head_detection"]
    assert (head.model_id, head.display_name, head.conf) == ("chicken_head", "鸡头检测", 0.3)
    assert head.names == {}          # 未 load，类别名在 load 之后才从模型/配置补齐
    assert head.labels == {0: "head"}
    assert adapters["heat_stress_detection"].model_id == "heat_stress"
    assert default_capability(config) == "chicken_head_detection"


def test_disabled_and_reserved_keys_are_skipped(tmp_path):
    head_path, head_sha = _artifact(tmp_path, "chicken_head")
    config = _config(tmp_path, {
        "chicken_head": _model(head_path, head_sha, enabled=False),
        "package_root": "../model_library/packages",
    })
    # 一个都没启用 → 走测试替身，而不是抛错（allow_test_adapter=true 的历史行为）
    config.values["models"]["allow_test_adapter"] = True
    adapters = build_configured_adapters(config)
    assert [type(item) for item in adapters.values()] == [TestModelAdapter]
    catalog = model_catalog(config)
    assert [item["id"] for item in catalog] == ["chicken_head"]
    assert catalog[0]["enabled"] is False
    assert catalog[0]["format"] == "pt"


def test_broken_model_is_skipped_but_others_still_serve(tmp_path):
    heat_path, heat_sha = _artifact(tmp_path, "hs_detect", b"heat-v1")
    head_path, head_sha = _artifact(tmp_path, "chicken_head", b"head-v1")
    config = _config(tmp_path, {
        "heat_stress": _model(heat_path, heat_sha),
        # 哈希写错：只应挤掉这一个模型
        "chicken_head": _model(head_path, "0" * 64, capability="chicken_head_detection"),
    })

    adapters = build_configured_adapters(config)

    assert list(adapters) == ["heat_stress_detection"]


def test_all_models_failed_raises_with_model_names(tmp_path):
    config = _config(tmp_path, {
        "chicken_head": {"enabled": True, "path": "../models/missing/best.pt"},
    })
    with pytest.raises(RuntimeError, match="全部装配失败"):
        build_configured_adapters(config)


def test_duplicate_capability_is_rejected(tmp_path):
    first_path, first_sha = _artifact(tmp_path, "a")
    second_path, second_sha = _artifact(tmp_path, "b")
    config = _config(tmp_path, {
        "first": _model(first_path, first_sha, capability="same_detection"),
        "second": _model(second_path, second_sha, capability="same_detection"),
    })
    with pytest.raises(RuntimeError, match="能力重复"):
        build_configured_adapters(config)


def test_engine_rejects_unknown_capability():
    class Adapter:
        def health(self):
            return "ok"

    class Runtime:
        adapters = {"heat_stress_detection": Adapter()}

    with pytest.raises(RuntimeError, match="未启用"):
        _require_capability(Runtime(), "chicken_head_detection")


def test_engine_reports_model_that_failed_to_load():
    class Adapter:
        def health(self):
            return "unavailable"

    class Runtime:
        adapters = {"chicken_head_detection": Adapter()}

        def load_error(self, capability):
            return "模型不存在：/models/chicken_head/weights/ChicHead-n-best.pt"

    with pytest.raises(RuntimeError, match="模型不存在"):
        _require_capability(Runtime(), "chicken_head_detection")


def test_injected_runtime_without_adapters_is_not_gated():
    """单测/外部注入的运行时没有 adapters，能力分派由调用方负责，不该被拦。"""
    _require_capability(object(), "anything_detection")


def test_test_adapter_keeps_simulated_environment_runnable():
    """开发配置只装了测试替身时，别让「智能检测」一启动就失败（旧行为保留）。"""
    from app.robot_core.inference import InferenceRuntime

    adapter = TestModelAdapter()
    runtime = InferenceRuntime({adapter.capability: adapter})
    runtime.start()
    assert _require_capability(runtime, "heat_stress_detection") == adapter.capability


def test_inspection_service_passes_capability_to_the_engine(tmp_path, monkeypatch):
    monkeypatch.setattr("app.robot_core.inspection.service.data_root", lambda _: tmp_path)
    monkeypatch.setattr("app.robot_core.inspection.paths.data_root", lambda _: tmp_path)
    captured = {}

    def runner(_config, **kwargs):
        captured.update(kwargs)
        return {"state": "completed"}

    config = PlatformConfig(tmp_path / "config.yaml",
                            {"storage": {"media_root": str(tmp_path / "inspection")}})
    service = InspectionService(config, runner)
    try:
        value = service.start({"task_run_id": "cap-test", "capability": "chicken_head_detection"})
        assert value["capability"] == "chicken_head_detection"
    finally:
        service.close(timeout=10)
    assert captured["capability"] == "chicken_head_detection"
    assert captured["pipeline"] == "inference"


def test_inspection_service_rejects_malformed_capability(tmp_path, monkeypatch):
    monkeypatch.setattr("app.robot_core.inspection.service.data_root", lambda _: tmp_path)
    monkeypatch.setattr("app.robot_core.inspection.paths.data_root", lambda _: tmp_path)
    config = PlatformConfig(tmp_path / "config.yaml",
                            {"storage": {"media_root": str(tmp_path / "inspection")}})
    service = InspectionService(config, lambda *_a, **_k: None)
    with pytest.raises(ValueError, match="capability"):
        service.start({"task_run_id": "bad-cap", "capability": "chicken head"})
