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
            "imgsz": int(settings.get("imgsz", 640)),
            "conf": float(settings.get("conf", 0.25)),
            "path": artifact_path(settings),
            "sha256": str(settings.get("sha256") or ""),
        })
    return items
