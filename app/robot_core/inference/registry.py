from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable, Mapping

from app.common.models import (
    RESERVED_MODEL_KEYS, capability_profile, configured_models,
    default_capability as _default_capability, model_catalog as _model_catalog,
)
from app.robot_core.common.config import PlatformConfig

from .heat_stress import YoloDetectionAdapter
from .package import ModelPackage
from .rtmdet import RtmdetOnnxAdapter
from .runtime import ModelAdapter, TestModelAdapter

logger = logging.getLogger(__name__)

AdapterBuilder = Callable[[str, ModelPackage, Mapping[str, Any], Path], ModelAdapter]


class ModelAdapterRegistry:
    def __init__(self) -> None:
        self._builders: dict[str, AdapterBuilder] = {}

    def register(self, kind: str, builder: AdapterBuilder) -> None:
        if not kind or kind in self._builders:
            raise ValueError(f"invalid or duplicate model adapter kind: {kind}")
        self._builders[kind] = builder

    def create(self, kind: str, package: ModelPackage, settings: Mapping[str, Any],
               media_root: Path | None, *, model_id: str) -> ModelAdapter:
        try:
            return self._builders[kind](model_id, package, settings, media_root)
        except KeyError as error:
            raise ValueError(f"no ModelAdapter registered for kind: {kind}") from error


def _yolo_builder(model_id: str, package: ModelPackage, settings: Mapping[str, Any],
                  media_root: Path | None) -> ModelAdapter:
    return YoloDetectionAdapter(
        package,
        model_id=model_id,
        capability=settings.get("capability") or None,
        display_name=settings.get("display_name") or None,
        media_root=media_root,
        device=str(settings.get("device", "cpu")),
        imgsz=int(settings.get("imgsz", 640)),
        conf=float(settings.get("conf", 0.25)),
        iou=float(settings.get("iou", 0.7)),
        cpu_threads=settings.get("cpu_threads", 4),
        expected_sha256=settings.get("sha256") or None,
        labels=settings.get("labels") or None,
    )


def _heat_stress_builder(model_id: str, package: ModelPackage, settings: Mapping[str, Any],
                         media_root: Path | None) -> ModelAdapter:
    """历史型号名兼容：``adapter: heat_stress`` 与 ``adapter: yolo`` 等价。"""
    return _yolo_builder("heat_stress", package, settings, media_root)


def _rtmdet_builder(model_id: str, package: ModelPackage, settings: Mapping[str, Any],
                    media_root: Path | None) -> ModelAdapter:
    return RtmdetOnnxAdapter(
        package,
        model_id=model_id,
        capability=settings.get("capability") or None,
        display_name=settings.get("display_name") or None,
        media_root=media_root,
        conf=float(settings.get("conf", 0.30)),
        iou=float(settings.get("iou", 0.65)),
        max_det=int(settings.get("max_det", 300)),
        cpu_threads=settings.get("cpu_threads", 4),
        expected_sha256=settings.get("sha256") or None,
        labels=settings.get("labels") or None,
        imgsz=settings.get("imgsz") or [1280, 640],
    )


def default_registry() -> ModelAdapterRegistry:
    registry = ModelAdapterRegistry()
    registry.register("yolo", _yolo_builder)
    registry.register("heat_stress", _heat_stress_builder)
    registry.register("rtmdet", _rtmdet_builder)
    return registry


def configured_model_settings(config: PlatformConfig) -> dict[str, Mapping[str, Any]]:
    """返回已启用的模型配置（跳过保留键），保持 YAML 里的顺序。"""
    return configured_models(config.values)


def default_capability(config: PlatformConfig) -> str | None:
    """前端/任务不指定能力时用哪个；未配置时返回 None，由调用方回落到老默认。"""
    return _default_capability(config.values)


def model_profile(config: PlatformConfig, capability: str | None) -> dict[str, Any] | None:
    """按能力名取行为档案（inference / saveStrategy / pairedInputs / groupRules）。"""
    return capability_profile(config.values, capability)


def model_catalog(config: PlatformConfig) -> list[dict[str, Any]]:
    """配置里声明了哪些模型（含未启用的），供运行环境页与排障使用。"""
    return _model_catalog(config.values)


def _resolve_package(config: PlatformConfig, model_id: str, settings: Mapping[str, Any]) -> ModelPackage:
    package_value = settings.get("package")
    if package_value:
        return ModelPackage.load(config.source.parent / str(package_value), expected_model_id=model_id)
    artifact = config.source.parent / str(settings.get("path", ""))
    return ModelPackage.from_artifact(
        artifact, model_id=model_id, version=settings.get("version"),
        adapter_version=str(settings.get("adapter_version", "1")),
        result_schema=str(settings.get("result_schema", "object-detection.v1")),
    )


def build_configured_adapters(config: PlatformConfig, *, strict: bool = False) -> dict[str, ModelAdapter]:
    """按 ``models`` 配置装配全部已启用模型，返回 ``{capability: adapter}``。

    单个模型装配失败（文件缺失、哈希不符、类型写错）只跳过该模型并记 error 日志：
    现场常见的是「新模型权重没拷，旧模型还得继续跑」，不能因为一个模型装配失败
    让另一个能力也瘫掉。全部失败或一个都没启用时，才按 ``allow_test_adapter``
    兜底或直接报错（此时进程本来也没有可用模型）。
    """
    adapters: dict[str, ModelAdapter] = {}
    failures: list[str] = []
    try:
        media_root: Path | None = config.path("storage", "media_root")
    except (KeyError, TypeError):
        media_root = None
    for model_id, settings in configured_model_settings(config).items():
        try:
            package = _resolve_package(config, model_id, settings)
            kind = str(settings.get("adapter") or "yolo")
            adapter = default_registry().create(kind, package, settings, media_root, model_id=model_id)
        except Exception as error:  # noqa: BLE001 - 单模型坏掉不能拖垮整机
            failures.append(f"{model_id}: {error}")
            logger.error("模型装配失败，已跳过：%s（%s）", model_id, error)
            continue
        if adapter.capability in adapters:
            raise RuntimeError(f"模型能力重复：{adapter.capability}（{model_id}）")
        adapters[adapter.capability] = adapter
    if not adapters:
        if failures:
            raise RuntimeError("models 配置的模型全部装配失败：" + "；".join(failures))
        models = config.values.get("models", {})
        allow_test = bool(models.get("allow_test_adapter", False)) if isinstance(models, Mapping) else False
        if allow_test:
            adapter = TestModelAdapter()
            adapters[adapter.capability] = adapter
        else:
            raise RuntimeError("no verified production model package configured")
    elif failures and strict:
        raise RuntimeError("部分模型装配失败：" + "；".join(failures))
    return adapters
