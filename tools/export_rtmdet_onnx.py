"""在训练机（WSL + mmdet 环境）把 RTMDet-tiny paired 权重导出为 end2end ONNX。

用法（在机器人项目的 robot-backend 目录或任意位置执行均可）：

    python tools/export_rtmdet_onnx.py \
        --config /path/to/rtmdet_dead_top_bottom_paired.py \
        --checkpoint /path/to/rtmdet_tiny/best.pth \
        --output models/dead_chicken/weights/rtmdet-tiny-paired-best.onnx

依赖：mmdeploy（pip install mmdeploy）与训练时的 mmdet/mmcv 环境。
导出后请用 86 对测试集（dataset/coco/paired）复算一次 mAP50，确认接近 0.825，
再把 onnx 拷到机器人 `robot-backend/models/dead_chicken/weights/`，
并在 configs/hardware.yaml 的 `dead_chicken_rtmdet.sha256` 填上文件哈希。
"""

from __future__ import annotations

import argparse
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description="Export RTMDet paired checkpoint to end2end ONNX")
    parser.add_argument("--config", required=True, help="rtmdet_dead_top_bottom_paired.py")
    parser.add_argument("--checkpoint", required=True, help="rtmdet_tiny/best.pth")
    parser.add_argument("--output", required=True, help="输出 onnx 路径")
    args = parser.parse_args()

    try:
        from mmdeploy.apis import torch2onnx
        from mmdeploy.apis.utils import build_task_processor
        from mmdeploy.utils import get_input_shape, load_config as load_deploy_config
    except ImportError as error:  # pragma: no cover - 训练机环境
        raise SystemExit("需要 mmdeploy：pip install mmdeploy mmdeploy-runtime") from error

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    # mmdeploy 的 RTMDet 配置：输入固定 1280x640，输出 dets [1,N,5] + labels [1,N]，
    # 适配器 app/robot_core/inference/rtmdet.py 按这个格式解析。
    deploy_cfg = {
        "onnx_config": {
            "type": "onnx",
            "export_params": True,
            "opset_version": 11,
            "input_names": ["input"],
            "output_names": ["dets", "labels"],
            "input_shape": [1280, 640],  # (w, h)
        },
        "backend_config": {"type": "onnxruntime"},
        "codebase_config": {"type": "mmdet", "task": "ObjectDetection", "post_processing": {
            "score_thr": 0.05, "max_output_boxes_per_class": 100, "nms_pre": 1000,
            "model_type": "end2end",
        }},
    }
    torch2onnx(
        args.checkpoint,
        deploy_cfg,
        args.config,
        str(output),
        device="cuda:0",
    )
    print(f"导出完成：{output}")


if __name__ == "__main__":
    main()
