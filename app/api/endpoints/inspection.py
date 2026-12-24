"""Inspection tasks, JSON results and opening task directories."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse

from app.api.deps import get_inspection_service
from app.api.validation import ensure_camera_id, ensure_id
from app.common.exceptions import AppError, ValidationFailed
from app.common.responses import ok, trace_of
from app.common.local_folder import reveal_in_file_manager
from app.schemas.inspection import StartInspectionRequest
from app.services.inspection import InspectionService
from app.services import inspection_compare as compare_service
from app.services import inspection_report as report_service

router = APIRouter()


@router.post("/inspections", tags=["inspection"])
async def start_inspection(
    request: Request,
    body: StartInspectionRequest,
    inspection: InspectionService = Depends(get_inspection_service),
) -> dict:
    return ok(await inspection.start(body), trace_of(request))


@router.post("/inspections/{task_run_id}/stop", tags=["inspection"])
async def stop_inspection(
    request: Request,
    task_run_id: str,
    inspection: InspectionService = Depends(get_inspection_service),
) -> dict:
    ensure_id(task_run_id)
    return ok(await inspection.stop(task_run_id), trace_of(request))


@router.get("/inspections/active", tags=["inspection"])
async def active_inspection(
    request: Request,
    inspection: InspectionService = Depends(get_inspection_service),
) -> dict:
    """当前正在跑的任务；没有则 ``{"state": "idle"}``。

    必须声明在 ``/inspections/{task_run_id}`` **之前**，否则 "active" 会被当成任务 ID
    去吃 400（ID 字符集校验）。前端靠它显示"正在跑什么"并拦截第二个启动请求——
    巡检域只有一个任务槽位（worker 里 `_thread` 非空即拒绝）。
    """
    return ok(await inspection.active(), trace_of(request))


def _cams_root():
    from pathlib import Path as _Path
    return _Path(__file__).resolve().parents[3] / "data" / "cams"


def _task_folder(folder: str):
    try:
        return report_service.resolve_task_folder(_cams_root(), folder)
    except ValueError as error:
        raise ValidationFailed(str(error)) from error
    except FileNotFoundError as error:
        raise AppError("任务文件夹不存在", code="NOT_FOUND", status_code=404) from error


@router.get("/inspections/tasks", tags=["inspection"])
def list_inspection_tasks(request: Request) -> dict:
    """已完成任务文件夹列表（供「生成巡检报告」选任务）。"""
    return ok({"items": report_service.list_tasks(_cams_root())}, trace_of(request))


@router.get("/inspections/tasks/{folder}/events", tags=["inspection"])
def list_inspection_events(request: Request, folder: str) -> dict:
    """任务下成组事件列表（含笼号，供报告弹窗校对）。"""
    directory = _task_folder(folder)
    return ok({"items": report_service.list_events(directory)}, trace_of(request))


@router.post("/inspections/tasks/{folder}/report", tags=["inspection"])
async def generate_inspection_report(request: Request, folder: str) -> dict:
    """读取任务目录生成 report.html + report.json（含 cam05 笼号 OCR）。"""
    directory = _task_folder(folder)
    payload = await asyncio.to_thread(report_service.build_report, directory)
    return ok({
        "folder": folder,
        "generatedAt": payload["generatedAt"],
        "summary": payload["summary"],
        "events": payload["events"],
        "cameraStats": payload["cameraStats"],
        "missing": payload["missing"],
        "reportUrl": f"/api/v1/inspections/tasks/{folder}/report",
    }, trace_of(request))


@router.get("/inspections/tasks/{folder}/report", tags=["inspection"])
def get_inspection_report(folder: str):
    """直出 report.html，浏览器可直接打开/打印。"""
    directory = _task_folder(folder)
    path = directory / "report" / "report.html"
    if not path.is_file():
        raise AppError("报告尚未生成", code="REPORT_NOT_FOUND", status_code=404)
    return FileResponse(path, media_type="text/html; charset=utf-8", filename="report.html")


@router.put("/inspections/tasks/{folder}/events/{event_id}/cage", tags=["inspection"])
async def update_inspection_event_cage(request: Request, folder: str, event_id: str, body: dict) -> dict:
    """人工校正笼号：写回 event.json / index.json 并重新生成报告。"""
    directory = _task_folder(folder)
    if not event_id or "/" in event_id or "\\" in event_id or ".." in event_id:
        raise ValidationFailed("非法的事件编号")
    try:
        event = report_service.update_event_cage(directory, event_id, str(body.get("cageNumber") or "").strip())
    except FileNotFoundError as error:
        raise AppError("事件不存在", code="NOT_FOUND", status_code=404) from error
    await asyncio.to_thread(report_service.build_report, directory, ocr=False)
    return ok({"event": event}, trace_of(request))


@router.get("/inspections/tasks/{folder}/events/{event_id}/images/{filename}", tags=["inspection"])
def get_inspection_event_image(folder: str, event_id: str, filename: str):
    """事件结果图（双模型对比 HTML 内嵌引用；只允许事件目录内的 jpg）。"""
    directory = _task_folder(folder)
    for value in (event_id, filename):
        if not value or "/" in value or "\\" in value or ".." in value:
            raise ValidationFailed("非法的事件路径")
    if not filename.lower().endswith((".jpg", ".jpeg")):
        raise ValidationFailed("仅支持 jpg 图片")
    event_root = (directory / "events" / event_id).resolve()
    path = (event_root / filename).resolve()
    if path.parent != event_root or not path.is_file():
        raise AppError("事件图片不存在", code="NOT_FOUND", status_code=404)
    return FileResponse(path, media_type="image/jpeg")


@router.post("/inspections/compare", tags=["inspection"])
async def generate_inspection_compare(request: Request, body: dict) -> dict:
    """双模型对比（方式 A）：选两个已完成任务，生成 compare.html + compare.json。"""
    folder_a = str((body or {}).get("folderA") or "").strip()
    folder_b = str((body or {}).get("folderB") or "").strip()
    if not folder_a or not folder_b:
        raise ValidationFailed("请选择两个任务文件夹")
    if folder_a == folder_b:
        raise ValidationFailed("请选择两个不同的任务")
    for folder in (folder_a, folder_b):
        _task_folder(folder)
    payload = await asyncio.to_thread(compare_service.build_comparison, _cams_root(), folder_a, folder_b)
    return ok({
        "folderA": folder_a,
        "folderB": folder_b,
        "generatedAt": payload["generatedAt"],
        "tasks": payload["tasks"],
        "classes": payload["classes"],
        "layers": payload["layers"],
        "cages": payload["cages"],
        "htmlUrl": f"/api/v1/inspections/compare/{folder_a}/{folder_b}",
    }, trace_of(request))


@router.get("/inspections/compare/{folder_a}/{folder_b}", tags=["inspection"])
def get_inspection_compare(folder_a: str, folder_b: str):
    """直出对比 HTML，供 iframe 预览/打印。"""
    try:
        directory_a = report_service.resolve_task_folder(_cams_root(), folder_a)
        directory_b = report_service.resolve_task_folder(_cams_root(), folder_b)
    except ValueError as error:
        raise ValidationFailed(str(error)) from error
    except FileNotFoundError as error:
        raise AppError("任务文件夹不存在", code="NOT_FOUND", status_code=404) from error
    del directory_a, directory_b
    path = compare_service.comparison_output_dir(_cams_root(), folder_a, folder_b) / "compare.html"
    if not path.is_file():
        raise AppError("对比结果尚未生成", code="REPORT_NOT_FOUND", status_code=404)
    return FileResponse(path, media_type="text/html; charset=utf-8", filename="compare.html")


@router.get("/inspections/{task_run_id}", tags=["inspection"])
async def inspection_status(
    request: Request,
    task_run_id: str,
    inspection: InspectionService = Depends(get_inspection_service),
) -> dict:
    ensure_id(task_run_id)
    return ok(await inspection.status(task_run_id), trace_of(request))


@router.get("/inspections/{task_run_id}/file", tags=["inspection"])
async def inspection_file(
    task_run_id: str,
    path: str = Query(..., description="相对任务目录的路径，如 cam01/video.mkv"),
    inspection: InspectionService = Depends(get_inspection_service),
):
    """下载任务目录内的单个产物（视频 / 音频 / 检测记录）。

    只允许任务目录内部：先 resolve 再判断包含关系，`..` 与软链接都会被展开后拦下。
    """
    from fastapi.responses import FileResponse

    from app.common.exceptions import AppError
    from app.common.media_types import mime_for

    directory = await _task_directory(inspection, task_run_id)
    base = directory.resolve()
    target = (base / path).resolve()
    if target != base and base not in target.parents:
        raise AppError("非法的文件路径", code="ARTIFACT_FORBIDDEN", status_code=400)
    if not target.is_file():
        raise AppError(f"文件不存在：{path}", code="ARTIFACT_NOT_FOUND", status_code=404)
    return FileResponse(target, media_type=mime_for(target.name), filename=target.name)


@router.get("/inspections/{task_run_id}/cameras/{camera_id}/frame", tags=["inspection"])
async def inspection_frame(
    task_run_id: str,
    camera_id: str,
    inspection: InspectionService = Depends(get_inspection_service),
):
    """该路「最新一帧」JPEG，给检测页帧墙与采集页的降级预览用。

    文件由 worker 覆盖写（``<cam>/.live/latest.jpg``），这里只做直出：
    8 路 × 1–2 fps 若每次走 IPC 取图，代价远高于读一个已经编码好的文件。
    帧图恒为带框图（没有目标时就是原帧），不再区分 annotated。
    """
    from fastapi.responses import FileResponse

    from app.common.exceptions import AppError

    ensure_id(task_run_id)
    ensure_camera_id(camera_id)
    directory = await _task_directory(inspection, task_run_id)
    target = directory / camera_id / ".live" / "latest.jpg"
    if not target.is_file():
        raise AppError("该路暂无实时帧（任务未开始或已结束）", code="FRAME_NOT_FOUND", status_code=404)
    return FileResponse(
        target,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store, max-age=0"},
    )


@router.get("/inspections/{task_run_id}/detections", tags=["inspection"])
async def inspection_detections(
    request: Request,
    task_run_id: str,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    cameraId: str | None = Query(default=None, description="只读该路；缺省按相机顺序合并"),
    inspection: InspectionService = Depends(get_inspection_service),
) -> dict:
    ensure_id(task_run_id)
    if cameraId is not None:
        ensure_camera_id(cameraId)
    return ok(await inspection.detections(task_run_id, offset, limit, cameraId), trace_of(request))


@router.get("/inspections/{task_run_id}/results", tags=["inspection"])
async def inspection_results(
    request: Request,
    task_run_id: str,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    cameraId: str | None = Query(default=None, description="只读该路；缺省按相机顺序合并"),
    inspection: InspectionService = Depends(get_inspection_service),
) -> dict:
    ensure_id(task_run_id)
    if cameraId is not None:
        ensure_camera_id(cameraId)
    return ok(await inspection.detections(task_run_id, offset, limit, cameraId), trace_of(request))


async def _task_directory(inspection, task_run_id):
    from pathlib import Path
    from app.common.exceptions import AppError
    ensure_id(task_run_id)
    status = await inspection.status(task_run_id)
    value = status.get('outputDir')
    root = Path(__file__).resolve().parents[3] / 'data' / 'cams'
    directory = Path(value).resolve() if value else None
    if directory is None or directory == root.resolve() or not directory.is_relative_to(root.resolve()) or not directory.is_dir():
        raise AppError('任务文件夹不存在', code='NOT_FOUND', status_code=404)
    return directory


@router.post('/inspections/{task_run_id}/open', tags=['inspection'])
async def open_inspection_directory(request: Request, task_run_id: str,
                                    inspection: InspectionService = Depends(get_inspection_service)):
    directory = await _task_directory(inspection, task_run_id)
    opened, detail = await asyncio.to_thread(reveal_in_file_manager, str(directory))
    payload = dict(opened=opened, dir=str(directory))
    if not opened:
        payload['detail'] = detail
    return ok(payload, trace_of(request))
