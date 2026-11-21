from __future__ import annotations

from dataclasses import asdict

from app.robot_core.common.config import load_config
from app.robot_core.contracts import InferenceRequest
from app.robot_core.inference import (
    InferenceRuntime, TestModelAdapter, build_configured_adapters,
    configured_model_settings, default_capability,
)
from app.ipc import JsonSocketServer

from .common import check_output, configure_logging, parser, run


def _model_report(config, runtime: InferenceRuntime) -> tuple[list[dict], list[str]]:
    """当前装载的模型清单 + 配置里声明却没能装载的模型编号。"""
    models = [
        {"capability": capability, "modelId": adapter.model_id,
         "modelVersion": adapter.model_version,
         "modelSha256": getattr(adapter, "model_sha256", None),
         "adapterVersion": getattr(adapter, "adapter_version", "1"),
         "resultSchema": adapter.result_schema, "health": adapter.health(),
         "loadError": runtime.load_error(capability)}
        for capability, adapter in runtime.adapters.items()
    ]
    loaded = {item["modelId"] for item in models if item["health"] == "ok"}
    failed = [model_id for model_id in configured_model_settings(config) if model_id not in loaded]
    return models, failed


def main() -> None:
    args = parser("inference-worker").parse_args()
    config = load_config(args.config)
    configure_logging(config, "inference-worker")
    adapters = build_configured_adapters(config)
    runtime = InferenceRuntime(adapters)
    # 容错启动：单个模型权重缺失只让该能力不可用，其它模型照常服务。
    runtime.start(tolerant=True)
    if args.check:
        models, failed = _model_report(config, runtime)
        check_output("inference-worker", config, {
            "capabilities": list(runtime.adapters),
            "readyCapabilities": runtime.ready_capabilities(),
            "defaultCapability": default_capability(config),
            "productionModels": sum(1 for value in runtime.adapters.values() if not isinstance(value, TestModelAdapter)),
            "models": models,
            "failedModels": failed,
        })
        return

    async def handler(request):
        if request.get("operation") == "health":
            models, failed = _model_report(config, runtime)
            return {
                "service": "inference-worker", "state": "ok" if not failed else "degraded",
                "capabilities": list(runtime.adapters),
                "readyCapabilities": runtime.ready_capabilities(),
                "defaultCapability": default_capability(config),
                "models": models,
                "failedModels": failed,
            }
        if request.get("operation") != "predict":
            raise ValueError("unsupported operation")
        prediction = InferenceRequest.from_dict(request)
        return asdict(runtime.predict(prediction))

    try:
        run(JsonSocketServer(config.path("ipc", "inference_worker"), handler).serve_forever)
    finally:
        runtime.stop()


if __name__ == "__main__":
    main()
