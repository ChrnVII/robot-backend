"""Validate selected inputs before reserving a worker or allocating output."""
from typing import Mapping, Sequence, Any

from app.common.cameras import ptz_camera_id
from app.robot_core.common.config import PlatformConfig


def camera_config(
    config: PlatformConfig, mode: str, camera_ids: Sequence[str] | None = None,
) -> dict[str, Mapping[str, Any]]:
    devices = config.values.get("devices", {})
    cameras = devices.get("cameras", {})
    items = cameras.get("items", []) if isinstance(cameras, Mapping) else []
    values: dict[str, Mapping[str, Any]] = {}
    for item in items:
        if item.get("enabled", True):
            camera_id = str(item.get("id", item.get("camera_id", ""))).strip()
            if camera_id:
                values[camera_id] = item
    if not values and isinstance(devices.get("camera"), Mapping):
        item = dict(devices["camera"])
        # 编号与相机目录共用同一兜底，避免两处各写一份（旧代码 str(None) 会得到 "None"）
        values[ptz_camera_id(config.values)] = item
    if mode not in {"single", "four", "eight", "custom"}:
        raise ValueError("mode must be single, four, eight, or custom")
    count = {"single": 1, "four": 4, "eight": 8}.get(mode, 0)
    if camera_ids:
        if not 1 <= len(camera_ids) <= 8:
            raise ValueError("camera_ids must contain between 1 and 8 cameras")
        if len(set(camera_ids)) != len(camera_ids):
            raise ValueError("camera_ids must not contain duplicates")
        missing = [camera_id for camera_id in camera_ids if camera_id not in values]
        if missing:
            raise ValueError(f"requested cameras are not enabled: {', '.join(missing)}")
        selected = [(camera_id, values[camera_id]) for camera_id in camera_ids]
    else:
        if mode == "custom":
            raise ValueError("mode=custom requires camera_ids")
        selected = list(values.items())[:count]
    if not camera_ids and len(selected) != count:
        raise ValueError(f"mode={mode} requires {count} enabled cameras, configured {len(selected)}")
    return dict(selected)




def detection_cameras(profile, pipeline, cameras):
    if not profile or profile.get("saveStrategy") != "group":
        return list(cameras)
    if pipeline != "frames":
        raise ValueError("成组检测模型只支持检测（pipeline=frames），不能用于采集/只录像")
    gate = profile.get("cageGate")
    if not gate:
        return list(cameras)
    reference = gate["camera"]
    if reference not in cameras:
        raise ValueError(f"死鸡检测必须选择编号相机 {reference}")
    targets = [key for key in cameras if key in profile["detectCameras"]]
    if not targets:
        raise ValueError("模型 detect_cameras 与本次任务相机无交集")
    return targets
