"""``models`` 配置段的纯解析。

装配层（``app.robot_core.inference``）与展示层（``app.services.workbench``）都要读这张表，
所以放在 ``app.common`` 里，不带任何运行时依赖——服务层不允许反向 import robot_core。

约定：``models`` 是扁平的，每个键一个模型；三个保留键不是模型：
``package_root``（历史遗留）、``allow_test_adapter``（兜底开关）、``default_capability``（默认能力）。
"""

from __future__ import annotations

from typing import Any, Mapping

RESERVED_MODEL_KEYS = frozenset({"package_root", "allow_test_adapter", "default_capability"})


def models_section(values: Mapping[str, Any]) -> Mapping[str, Any]:
    models = values.get("models", {})
    return models if isinstance(models, Mapping) else {}


def configured_models(values: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """已启用的模型（跳过保留键），保持 YAML 里的顺序。"""
    result: dict[str, Mapping[str, Any]] = {}
    for model_id, settings in models_section(values).items():
        key = str(model_id)
        if key in RESERVED_MODEL_KEYS or not isinstance(settings, Mapping):
            continue
        if settings.get("enabled", False):
            result[key] = settings
    return result


def default_capability(values: Mapping[str, Any]) -> str | None:
    """任务/前端不指定能力时用哪个；未配置返回 None，由调用方回落历史默认。"""
    value = models_section(values).get("default_capability")
    return str(value) if value else None


def artifact_path(settings: Mapping[str, Any]) -> str:
    return str(settings.get("package") or settings.get("path") or "")


def model_format(settings: Mapping[str, Any]) -> str:
    explicit = str(settings.get("format") or "").strip().lower()
    if explicit:
        return explicit
    artifact = artifact_path(settings)
    return "onnx" if artifact.lower().endswith(".onnx") else "pt"


def model_profile(settings: Mapping[str, Any]) -> dict[str, Any] | None:
    """死鸡等特殊模型的“行为档案”：推理方式和保存方式；没有 profile 的模型走旧逻辑。"""
    raw = settings.get("profile")
    if not isinstance(raw, Mapping):
        return None
    inference = str(raw.get("inference") or "single").strip().lower()
    strategy = str(raw.get("save_strategy") or "change").strip().lower()
    paired_inputs: list[list[str]] = []
    for pair in raw.get("paired_inputs") or []:
        if isinstance(pair, (list, tuple)) and len(pair) == 2:
            paired_inputs.append([str(pair[0]), str(pair[1])])
    group_rules: dict[str, list[str]] = {}
    for key, cameras in dict(raw.get("group_rules") or {}).items():
        if isinstance(cameras, (list, tuple)):
            group_rules[str(key)] = [str(item) for item in cameras]
    def _range(value):
        if isinstance(value, (list, tuple)) and len(value) == 2:
            left, right = float(value[0]), float(value[1])
            if 0 <= left < right <= 1:
                return [left, right]
        return None

    cage_gate = None
    raw_gate = raw.get("cage_gate")
    if isinstance(raw_gate, Mapping):
        gate_range = _range(raw_gate.get("center_range")) or [0.38, 0.62]
        try:
            gate_score = float(raw_gate.get("min_score", 0.70))
        except (TypeError, ValueError):
            gate_score = 0.70
        cage_gate = {
            "camera": str(raw_gate.get("camera") or "cam05"),
            "centerRange": gate_range,
            "minScore": min(1.0, max(0.0, gate_score)),
        }

    def _optional_float(key):
        value = raw.get(key)
        if value is None or isinstance(value, bool):
            return None
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            return None
        return parsed if parsed > 0 else None

    gate_window = None
    raw_window = raw.get("gate_window")
    if isinstance(raw_window, Mapping):
        gate_window = {
            "frames": raw_window.get("frames", 10),
            "before": raw_window.get("before", 4),
            "after": raw_window.get("after", 5),
            "stride": raw_window.get("stride", 1),
            "maxWaitMs": raw_window.get("max_wait_ms", 600),
            "releaseSeconds": raw_window.get("release_seconds", 0.8),
            "syncToleranceMs": raw_window.get("sync_tolerance_ms", 60),
            "minAgree": raw_window.get("min_agree", 2),
        }
    ring_raw = raw.get("ring_frames")
    ring_frames = None
    if isinstance(ring_raw, (int, float)) and not isinstance(ring_raw, bool) and ring_raw > 0:
        ring_frames = int(ring_raw)

    return {
        "inference": inference if inference in {"single", "paired"} else "single",
        "saveStrategy": strategy if strategy in {"change", "group"} else "change",
        "pairedInputs": paired_inputs,
        "detectCameras": [str(item) for item in (raw.get("detect_cameras") or [])],
        "triggerClasses": [str(item) for item in (raw.get("trigger_classes") or [])],
        "trustedTriggerCameras": [str(item) for item in (raw.get("trusted_trigger_cameras") or [])],
        "groupRules": group_rules,
        "cageGate": cage_gate,
        "targetCenterRange": _range(raw.get("target_center_range")),
        "captureFps": _optional_float("capture_fps"),
        "mergeGapSeconds": _optional_float("merge_gap_seconds"),
        "cagePeriodSeconds": _optional_float("cage_period_seconds"),
        "gateFps": _optional_float("gate_fps"),
        "gateWindow": gate_window,
        "ringFrames": ring_frames,
    }


def capability_profile(values: Mapping[str, Any], capability: str | None) -> dict[str, Any] | None:
    """按能力名找对应模型的 profile；找不到返回 None（旧逻辑）。"""
    if not capability:
        return None
    for key, settings in models_section(values).items():
        if str(key) in RESERVED_MODEL_KEYS or not isinstance(settings, Mapping):
            continue
        if str(settings.get("capability") or "") == capability:
            return model_profile(settings)
    return None


def model_catalog(values: Mapping[str, Any]) -> list[dict[str, Any]]:
    """配置里声明了哪些模型（含未启用的），供运行环境页与排障使用。"""
    items: list[dict[str, Any]] = []
    for model_id, settings in models_section(values).items():
        key = str(model_id)
        if key in RESERVED_MODEL_KEYS or not isinstance(settings, Mapping):
            continue
        items.append({
            "id": key,
            "capability": str(settings.get("capability") or f"{key}_detection"),
            "displayName": str(settings.get("display_name") or key),
            "enabled": bool(settings.get("enabled", False)),
            "format": model_format(settings),
            "device": str(settings.get("device") or "cpu"),
            "imgsz": settings.get("imgsz", 640),
            "conf": float(settings.get("conf", 0.25)),
            "path": artifact_path(settings),
            "sha256": str(settings.get("sha256") or ""),
            "profile": model_profile(settings),
        })
    return items
