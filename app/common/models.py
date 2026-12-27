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
    if raw_gate is not None and not isinstance(raw_gate, Mapping):
        raise ValueError("cage_gate 必须是配置对象")
    if isinstance(raw_gate, Mapping):
        detect = raw.get("detect_cameras")
        if (strategy != "group" or inference != "single" or not isinstance(detect, list) or not detect
                or not isinstance(raw.get("trigger_classes"), list) or not raw["trigger_classes"]
                or any(cam not in group_rules.get(cam, []) for cam in detect)):
            raise ValueError("笼号检测必须配置 single、group、检测相机、目标类别和对应分组")
        gate_range = _range(raw_gate.get("center_range", [0.25, 0.75]))
        selection = _range(raw.get("selection_center_range", [0.38, 0.62]))
        gate_score = float(raw_gate.get("min_score", 0.70))
        if not gate_range or not selection or not (gate_range[0] <= selection[0] < selection[1] <= gate_range[1]):
            raise ValueError("selection_center_range 必须位于 cage_gate.center_range 内")
        if not 0 <= gate_score <= 1 or not _range(raw.get("target_center_range", [0.38, 0.62])):
            raise ValueError("笼号 min_score 或 target_center_range 无效")
        if "roi" in raw_gate:
            roi = raw_gate["roi"]
            if not isinstance(roi, list) or len(roi) != 4 or not _range(roi[::2]) or not _range(roi[1::2]):
                raise ValueError("cage_gate.roi 应为归一化的 [左, 上, 右, 下]")
        for name, low, high in (("ocr_fps", 1, 30), ("max_skew_ms", 0, 1000),
                                ("reference_timeout_ms", 100, 5000), ("fallback_fps", 0, 5),
                                ("capture_fps", .1, 60), ("cage_period_seconds", .1, 300),
                                ("merge_gap_seconds", .1, 300)):
            if name in raw and (type(raw[name]) not in (int, float) or not low <= raw[name] <= high):
                raise ValueError(f"{name} 应在 {low}～{high} 内")
        if raw.get("reference_timeout_ms", 1000) <= raw.get("max_skew_ms", 200):
            raise ValueError("reference_timeout_ms 必须大于 max_skew_ms")
        strategy_name = raw.get("strategy", "auto")
        if strategy_name not in ("auto", "review", "shadow"):
            raise ValueError("strategy 应为 auto、review 或 shadow")
        for name, low, high in (("max_primary_frames", 1, 2), ("buffer_budget_mb", 32, 2048),
                                ("decision_timeout_ms", 200, 15000)):
            if name in raw and (type(raw[name]) is not int or not low <= raw[name] <= high):
                raise ValueError(f"{name} 应为 {low}～{high} 的整数")
        calibration = raw.get("calibration", {})
        if (not isinstance(calibration, Mapping) or (calibration and
                (not isinstance(raw.get("calibration_id"), str) or not raw["calibration_id"].strip()))):
            raise ValueError("标定参数必须具有 calibration_id")
        for cam, item in calibration.items():
            if cam not in set(sum(group_rules.values(), [])) or not isinstance(item, Mapping):
                raise ValueError("标定相机不在分组内")
            delay = item.get("delay_ms", 0)
            if type(delay) is not int or not 0 <= delay <= 400:
                raise ValueError("delay_ms 必须在 0～400 ms 内")
            if "target_range" in item and not _range(item["target_range"]):
                raise ValueError("标定目标区域无效")
            if "verified" in item and type(item["verified"]) is not bool:
                raise ValueError("verified 必须是布尔值")
            columns = item.get("columns", {})
            if not isinstance(columns, Mapping) or any(not isinstance(k, str) or not k.isascii()
                    or not k.isdigit() or len(k) > 3 or type(v) is not int or v < 1 for k, v in columns.items()):
                raise ValueError("columns 须将字符串标牌号映射到正整数列号")
            if len(set(columns.values())) != len(columns):
                raise ValueError("同层标牌不能映射到重复列号")
            if columns and (not isinstance(item.get("coop_id"), str) or not item["coop_id"]
                            or type(item.get("row_no")) is not int or item["row_no"] < 1):
                raise ValueError("笼位映射需要 coop_id 和 row_no")
        if raw.get("max_skew_ms", 200) + max((v.get("delay_ms", 0) for v in calibration.values()), default=0) >= raw.get("reference_timeout_ms", 1000):
            raise ValueError("标定延迟与配对窗之和须小于参考超时")
        cage_gate = {
            "camera": str(raw_gate.get("camera") or "cam05"),
            "centerRange": gate_range,
            "roi": raw_gate.get("roi"),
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

    return {
        "inference": inference if inference in {"single", "paired"} else "single",
        "saveStrategy": strategy if strategy in {"change", "group"} else "change",
        "pairedInputs": paired_inputs,
        "detectCameras": [str(item) for item in (raw.get("detect_cameras") or [])],
        "triggerClasses": [str(item) for item in (raw.get("trigger_classes") or [])],
        "trustedTriggerCameras": [str(item) for item in (raw.get("trusted_trigger_cameras") or [])],
        "groupRules": group_rules,
        "cageGate": cage_gate,
        **({
            "strategy": strategy_name,
            "calibrationId": raw.get("calibration_id"),
            "calibration": {cam: {k: item[k] for k in ("delay_ms", "target_range", "verified", "columns",
                                                       "coop_id", "row_no") if k in item}
                            for cam, item in calibration.items()},
            "maxPrimaryFrames": raw.get("max_primary_frames", 2),
            "bufferBudgetMb": raw.get("buffer_budget_mb", 320),
            "decisionTimeoutMs": raw.get("decision_timeout_ms", 4600),
            "selectionCenterRange": selection,
            "ocrFps": raw.get("ocr_fps", raw.get("capture_fps", 5)),
            "maxSkewMs": raw.get("max_skew_ms", 200),
            "referenceTimeoutMs": raw.get("reference_timeout_ms", 1000),
            "fallbackFps": raw.get("fallback_fps", 0),
        } if cage_gate else {}),
        "targetCenterRange": _range(raw.get("target_center_range")),
        "captureFps": _optional_float("capture_fps"),
        "mergeGapSeconds": _optional_float("merge_gap_seconds"),
        "cagePeriodSeconds": _optional_float("cage_period_seconds"),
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
