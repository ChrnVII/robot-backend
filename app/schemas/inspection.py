"""巡检域出入参：StartInspectionRequest、StartVideoStreamRequest（camelCase 线上契约）。

校验规则对齐旧 Java DTO：模式枚举、ID/摄像头 ID 字符集、durationSeconds >= 0、最多 8 路。
"""

from typing import Annotated, Literal

from pydantic import BaseModel, Field

# 注意：pydantic 的 pattern 默认是「搜索」语义，等价旧 Java .matches() 需要加锚点
CameraId = Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,64}$")]
RunId = Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,128}$")]
# 能力名与配置里的 models.<id>.capability 一致；不传则由后端用 models.default_capability。
Capability = Annotated[str, Field(pattern=r"^[A-Za-z0-9._-]{1,64}$")]


class StartInspectionRequest(BaseModel):
    mode: Literal["single", "four", "eight", "custom"] = "single"
    taskRunId: RunId | None = None
    taskName: str = Field(default="巡检", min_length=1, max_length=80)
    durationSeconds: float = Field(default=0.0, ge=0.0)
    cameraIds: list[CameraId] = Field(default_factory=list, max_length=8)
    # frames = 只取帧检测并出结果图（不录像）；passthrough = 只录像；inference = 边录边检测。
    pipeline: Literal["inference", "passthrough", "frames"] = "inference"
    capability: Capability | None = None
    # 只录像的任务默认不解码；打开后额外产出 1 fps 帧图，供不支持 WebCodecs 的浏览器兜底预览。
    liveFrames: bool = False
    # 巡检结束后立即同步共享根目录到平台（由本地 FastAPI 后端跟踪终态触发，不传给 worker）。
    syncAfterFinish: bool = False


class StartVideoStreamRequest(BaseModel):
    mode: Literal["single", "four", "eight", "custom"] = "single"
    streamId: RunId | None = None
    durationSeconds: float = Field(default=0.0, ge=0.0)
    cameraIds: list[CameraId] = Field(default_factory=list, max_length=8)
