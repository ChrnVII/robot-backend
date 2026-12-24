"""RTMDet-tiny ONNX 检测适配器（onnxruntime，CPU 可用）。

与 ``YoloDetectionAdapter`` 输出约定一致（``object-detection.v1``）：
``{detections: [{class_id, label, confidence, bbox_xyxy}], count_by_label: {...}}``。

ONNX 由训练机用 mmdeploy 从 ``rtmdet_tiny/best.pth`` 导出（end2end，自带 NMS）：
输出约定为 ``dets`` [1, N, 5]（x1,y1,x2,y2,score，模型输入坐标系）与 ``labels`` [1, N]；
坐标在适配器里按预处理参数还原回原始图像坐标（去掉 letterbox 缩放与偏移）。

预处理：将 2560×720 左右拼接图等比缩放到 (1280, 640) 框内（保持比例、左上对齐），
再在右侧/下侧补 (114,114,114) 填满 1280×640，与训练时的 Resize+Pad 思路一致。
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from app.robot_core.contracts import InferenceRequest, InferenceResponse

from .package import ModelPackage

logger = logging.getLogger(__name__)


class RtmdetOnnxAdapter:
    """RTMDet-tiny（ONNX，end2end 输出）检测适配器。"""

    def __init__(
        self,
        package: ModelPackage | str | Path,
        *,
        model_id: str | None = None,
        capability: str | None = None,
        display_name: str | None = None,
        media_root: str | Path | None = None,
        conf: float = 0.25,
        iou: float = 0.7,
        cpu_threads: int = 4,
        expected_sha256: str | None = None,
        labels: Mapping[int | str, str] | None = None,
        imgsz: Any = (1280, 640),
    ) -> None:
        if isinstance(package, ModelPackage):
            self.package = package
        else:
            self.package = ModelPackage.from_artifact(
                package, model_id=model_id or "rtmdet",
                result_schema="object-detection.v1",
            )
        if expected_sha256 and self.package.sha256.lower() != expected_sha256.lower():
            raise ValueError(f"{model_id or self.package.model_id} 模型 SHA-256 与配置不一致")
        self.model_id = model_id or self.package.model_id
        self.capability = capability or f"{self.model_id}_detection"
        self.display_name = display_name or self.model_id
        self.model_version = self.package.version
        self.result_schema = self.package.result_schema
        self.model_sha256 = self.package.sha256
        self.adapter_version = self.package.adapter_version
        self.model_path = self.package.artifact
        self.media_root = Path(media_root).expanduser().resolve() if media_root else None
        self.conf, self.iou = float(conf), float(iou)
        width, height = (int(v) for v in (imgsz if isinstance(imgsz, (list, tuple)) else (imgsz, imgsz)))
        self.imgsz = (width, height)
        if isinstance(cpu_threads, bool) or not isinstance(cpu_threads, int) or not 1 <= cpu_threads <= 64:
            raise ValueError(f"models.{self.model_id}.cpu_threads must be an integer between 1 and 64")
        available = getattr(os, "process_cpu_count", os.cpu_count)() or 1
        self.cpu_threads = min(cpu_threads, max(1, available - 2))
        self.labels: dict[int, str] = {
            int(key): str(value) for key, value in dict(labels or {}).items()
        }
        self.session: Any = None
        self.input_name: str = ""
        self.names: Mapping[int, str] = dict(self.labels) or {0: "dead_top", 1: "dead_bottom"}

    # ---------- 生命周期 ---------- #

    def load(self) -> None:
        if not self.model_path.is_file():
            raise FileNotFoundError(f"{self.display_name}模型不存在：{self.model_path}")
        try:
            import onnxruntime as ort
        except ImportError as error:
            raise RuntimeError("RTMDet 适配器需要 onnxruntime：pip install onnxruntime") from error
        options = ort.SessionOptions()
        options.intra_op_num_threads = max(1, self.cpu_threads)
        options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(self.model_path), sess_options=options,
                                            providers=["CPUExecutionProvider"])
        self.input_name = self.session.get_inputs()[0].name
        logger.info("%s模型就绪：id=%s capability=%s path=%s labels=%s",
                    self.display_name, self.model_id, self.capability, self.model_path, dict(self.names))

    def warmup(self) -> None:
        if self.session is None:
            raise RuntimeError(f"{self.display_name}模型未加载")
        import numpy as np
        width, height = self.imgsz
        dummy = np.zeros((1, 3, height, width), dtype=np.float32)
        self.session.run(None, {self.input_name: dummy})

    def health(self) -> str:
        return "ok" if self.session is not None else "unavailable"

    def unload(self) -> None:
        self.session = None

    # ---------- 推理 ---------- #

    def predict(self, request: InferenceRequest) -> InferenceResponse:
        started = time.perf_counter()
        if self.session is None:
            return self._unhealthy(request)
        try:
            result = self._predict_one(self._source_for_request(request))
            return self._ok(request, result, round((time.perf_counter() - started) * 1000, 2))
        except (FileNotFoundError, ValueError) as error:
            return self._invalid(request, error)

    def predict_batch(self, requests: Sequence[InferenceRequest]) -> list[InferenceResponse]:
        requests = list(requests)
        if not requests:
            return []
        if len(requests) == 1:
            return [self.predict(requests[0])]
        return [self.predict(request) for request in requests]

    def _source_for_request(self, request: InferenceRequest) -> Any:
        image = (request.context or {}).get("image") if isinstance(request.context, Mapping) else None
        if image is None:
            raise ValueError("inference request has no image")
        return image

    def _predict_one(self, image: Any) -> dict[str, Any]:
        import numpy as np

        blob, meta = self._preprocess(image)
        outputs = self.session.run(None, {self.input_name: blob})
        dets, labels = self._decode(outputs)
        height, width = image.shape[:2]
        detections: list[dict[str, Any]] = []
        counts: dict[str, int] = {}
        for box, score, class_id in dets:
            if score < self.conf:
                continue
            x1, y1, x2, y2 = self._undo(box, meta)
            x1 = max(0.0, min(float(width), x1)); x2 = max(0.0, min(float(width), x2))
            y1 = max(0.0, min(float(height), y1)); y2 = max(0.0, min(float(height), y2))
            if x2 <= x1 or y2 <= y1:
                continue
            label = self.names.get(int(class_id), f"class_{int(class_id)}")
            counts[label] = counts.get(label, 0) + 1
            detections.append({
                "class_id": int(class_id), "label": label,
                "confidence": round(float(score), 6),
                "bbox_xyxy": [round(float(x1), 2), round(float(y1), 2), round(float(x2), 2), round(float(y2), 2)],
            })
        return {"detections": detections, "count_by_label": counts}

    def _preprocess(self, image: Any):
        import cv2
        import numpy as np

        target_w, target_h = self.imgsz
        src_h, src_w = image.shape[:2]
        scale = min(target_w / src_w, target_h / src_h)
        resized_w, resized_h = max(1, int(round(src_w * scale))), max(1, int(round(src_h * scale)))
        interpolation = cv2.INTER_LINEAR if scale >= 1 else cv2.INTER_AREA
        resized = cv2.resize(image, (resized_w, resized_h), interpolation=interpolation)
        canvas = np.full((target_h, target_w, 3), 114, dtype=np.uint8)
        canvas[:resized_h, :resized_w] = resized
        rgb = cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB).astype(np.float32)
        blob = np.ascontiguousarray(rgb.transpose(2, 0, 1)[None, ...])
        return blob, {"scale": scale}

    @staticmethod
    def _undo(box: Sequence[float], meta: Mapping[str, Any]) -> tuple[float, float, float, float]:
        scale = float(meta.get("scale") or 1.0) or 1.0
        x1, y1, x2, y2 = (float(value) / scale for value in box[:4])
        return x1, y1, x2, y2

    def _decode(self, outputs: Sequence[Any]) -> tuple[list[tuple[Sequence[float], float, int]], list[int]]:
        """解析 end2end 输出（dets + labels）；兼容单输出 [N,6]。"""
        import numpy as np

        arrays = [np.asarray(item) for item in outputs]
        if len(arrays) >= 2:
            dets = arrays[0]
            labels = arrays[1]
            if dets.ndim == 3:
                dets = dets[0]
            if labels.ndim >= 1:
                labels = labels.reshape(-1)
            rows: list[tuple[Sequence[float], float, int]] = []
            for index in range(len(dets)):
                row = dets[index]
                if len(row) < 5:
                    continue
                score = float(row[4])
                class_id = int(labels[index]) if index < len(labels) else 0
                rows.append((row[:4], score, class_id))
            return rows, [int(value) for value in labels]
        dets = arrays[0]
        if dets.ndim == 3:
            dets = dets[0]
        rows = []
        for row in dets:
            if len(row) < 6:
                continue
            # [x1, y1, x2, y2, score, label]
            rows.append((row[:4], float(row[4]), int(row[5])))
        return rows, [row[2] for row in rows]

    # ---------- 响应 ---------- #

    def _unhealthy(self, request: InferenceRequest) -> InferenceResponse:
        return InferenceResponse(request.request_id, request.capability, "model_unhealthy",
                                 self.model_version, error_stage="load",
                                 suggested_action=f"load {self.model_id} model",
                                 trace_id=request.trace_id, model_id=self.model_id,
                                 model_sha256=self.model_sha256)

    def _invalid(self, request: InferenceRequest, error: BaseException) -> InferenceResponse:
        return InferenceResponse(request.request_id, request.capability, "invalid_input",
                                 self.model_version, error_stage="input", suggested_action=str(error),
                                 trace_id=request.trace_id, model_id=self.model_id,
                                 model_sha256=self.model_sha256)

    def _ok(self, request: InferenceRequest, result: Mapping[str, Any], latency: float) -> InferenceResponse:
        return InferenceResponse(request.request_id, request.capability, "ok", self.model_version,
                                 result={**result, "latency_ms": latency},
                                 evidence_asset_ids=(request.asset_id,), trace_id=request.trace_id,
                                 model_id=self.model_id, model_sha256=self.model_sha256,
                                 latency_ms=latency, result_schema=self.result_schema)

    def annotate(self, image: Any, result: Mapping[str, Any]) -> Any:
        from .heat_stress import annotate_detections
        return annotate_detections(image, result)
