"""巡检报告：读取任务目录 → PDF（A4，参照 patrol_bottom 模板）+ report.json。

只依赖标准库 + reportlab（服务层边界，不 import robot_core）。
PDF 版式：
- 汇总页：标题/批次、深色统计条、位置清单表、统计口径、每路相机统计、缺失说明、生成时间；
- 证据页（每事件）：标题（层位+笼号）、下视角（带框）在左 / 上视角（原图）在右同一行，
  cam05 同步笼号画面在下方；同一行方便上下视角对比。
"""

from __future__ import annotations

import json
import logging
import re
from threading import RLock
from filelock import FileLock
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

TZ = ZoneInfo("Asia/Shanghai")
MISSING_REASON = {
    "no_frame": "该路无帧",
    "frame_too_old": "该路最新帧过旧（超过时间差）",
    "encode_failed": "该路图像编码失败",
    "write_failed": "该路图像写盘失败",
}
LAYER_LABELS = {"L1": "第1层", "L2": "第2层", "L3": "第3层", "L4": "第4层"}
CJK_FONT = "STSong-Light"


def layer_of(camera_id: str) -> str:
    digits = "".join(ch for ch in str(camera_id) if ch.isdigit())
    number = int(digits) if digits else 0
    return f"L{(number + 1) // 2}" if number >= 1 else "L0"


# ------------------------------------------------------------------ 目录安全

def resolve_task_folder(cams_root: Path, folder: str) -> Path:
    """按目录名定位任务文件夹；拒绝路径穿越，必须落在 cams 根下。"""
    name = str(folder or "").strip()
    if not name or "/" in name or "\\" in name or name in {".", ".."}:
        raise ValueError("非法的任务文件夹名")
    root = Path(cams_root).resolve()
    target = (root / name).resolve()
    if target.parent != root or not target.is_dir():
        raise FileNotFoundError("任务文件夹不存在")
    return target


def _read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


# ------------------------------------------------------------------ 任务列表

def list_tasks(cams_root: Path) -> list[dict[str, Any]]:
    root = Path(cams_root)
    if not root.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for directory in sorted((p for p in root.iterdir() if p.is_dir()), reverse=True):
        manifest = _read_json(directory / "task.json", {}) or {}
        events_dir = directory / "events"
        event_count = 0
        if events_dir.is_dir():
            event_count = sum(1 for p in events_dir.iterdir() if p.is_dir() and not p.name.startswith("."))
        items.append({
            "folder": directory.name,
            "taskName": str(manifest.get("taskName") or directory.name),
            "taskRunId": str(manifest.get("taskRunId") or ""),
            "mode": str(manifest.get("mode") or ""),
            "capability": str(manifest.get("capability") or ""),
            "saveStrategy": str(manifest.get("saveStrategy") or ("group" if event_count else "single")),
            "startedAt": manifest.get("startedAt"),
            "finishedAt": manifest.get("finishedAt") or directory.name.split("-", 1)[0],
            "events": event_count,
            "hasReport": (directory / "report" / "report.pdf").is_file()
                         and not (directory / "report" / ".pending").exists(),
            "mtime": directory.stat().st_mtime,
        })
    return items


# ------------------------------------------------------------------ 事件读写

def list_events(directory: Path) -> list[dict[str, Any]]:
    events_dir = directory / "events"
    if not events_dir.is_dir():
        return []
    events: list[dict[str, Any]] = []
    for child in sorted(events_dir.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        payload = _read_json(child / "event.json")
        if not isinstance(payload, Mapping):
            continue
        event = dict(payload)
        event.setdefault("eventId", child.name)
        events.append(event)
    events.sort(key=lambda item: str(item.get("time") or item.get("eventId") or ""))
    return events


_report_lock = RLock()


def _task_lock(directory):
    return FileLock(str(Path(directory) / ".report.lock"), timeout=60, is_singleton=True)


def get_location_engine():
    from app.db.database import get_engine
    return get_engine()


def sync_location(directory, event):
    """Update only the published assets of this event, from the locked task profile."""
    if not event.get("taskRunId") or not event.get("calibrationId"):
        return
    from sqlalchemy import text
    manifest = _read_json(directory / "task.json", {})
    profile = manifest.get("profile") or {}
    camera = event["triggerCameras"][0]
    view = profile.get("calibration", {}).get(camera, {})
    column = view.get("columns", {}).get(str(event.get("cageNumber")))
    cage_id = None
    if event["taskRunId"] != manifest.get("taskRunId") or profile.get("calibrationId") != event["calibrationId"]:
        raise ValueError("任务或标定版本与事件不一致")
    with get_location_engine().begin() as conn:
        if (column and view.get("verified") and profile.get("calibrationId") == event["calibrationId"]
                and event["taskRunId"] == manifest.get("taskRunId")):
            rows = conn.execute(text("""SELECT cage_id FROM cages WHERE enabled=1 AND coop_id=:coop
                AND row_no=:row AND column_no=:col AND layer_no=:layer"""),
                dict(coop=view["coop_id"], row=view["row_no"], col=column, layer=int(event["layer"][1:]))).all()
            if len(rows) == 1:
                cage_id = rows[0][0]
        conn.execute(text("""UPDATE media_assets SET cage_id=:cage WHERE task_run_id=:task
            AND waypoint_id=:event"""), dict(cage=cage_id, task=event["taskRunId"], event=event["eventId"]))
    event.update(cageId=cage_id, locationStatus="resolved" if cage_id else "unresolved")



class CageConflict(ValueError):
    pass


def _write_json(path, value):
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def update_event_cage(directory: Path, event_id: str, cage_number: str, revision: int = 0,
                      *, reason: str = "", operator: str = "") -> dict[str, Any]:
    if not event_id or Path(event_id).name != event_id or event_id in {".", ".."}:
        raise ValueError("非法的事件编号")
    if cage_number and not re.fullmatch(r"[0-9]{1,3}", cage_number):
        raise ValueError("笼号须为一至三位数字")
    path = directory / "events" / event_id / "event.json"
    with _report_lock, _task_lock(directory):
        if not path.is_file() or path.resolve().parent.parent != (directory / "events").resolve():
            raise FileNotFoundError("事件不存在")
        payload = _read_json(path)
        if not isinstance(payload, dict) or payload.get("eventId", event_id) != event_id:
            raise ValueError("事件文件损坏，已停止校正")
        if type(revision) is not int or revision != payload.get("revision", 0):
            raise CageConflict("笼号已被其他人修改，请重新生成报告后核对草稿")
        payload.setdefault("corrections", []).append({
            "before": payload.get("cageNumber"), "after": cage_number or None,
            "previousSource": payload.get("cageNumberSource"), "previousReason": payload.get("reviewReason"),
            "revision": revision + 1, "at": datetime.now(TZ).isoformat(timespec="seconds"),
            "reason": reason, "operator": operator or None,
        })
        payload.pop("locationQuery", None)
        payload.update(cageNumber=cage_number or None, revision=revision + 1,
                       cageNumberSource="manual" if cage_number else "pending",
                       confirmation="manual" if cage_number else None, cageId=None, locationStatus="unresolved",
                       reviewReason=None if cage_number else "manual_clear")
        report_dir = directory / "report"
        report_dir.mkdir(exist_ok=True)
        (report_dir / ".pending").touch()
        if payload.get("calibrationId"):
            payload["locationStatus"] = "pending"
        _write_json(path, payload)
        try:
            _rebuild_index(directory, list_events(directory))
        except OSError:
            logger.exception("校正已保存，索引待重建")
        return payload


def _rebuild_index(directory, events):
    fields = ("eventId", "time", "layer", "layerLabel", "triggerCameras", "savedCameras",
              "missingCameras", "images", "cageNumber", "cageNumberSource", "revision", "cageId", "locationStatus",
              "rowNo", "rowStatus", "rowReviewReason", "rowKind", "rowFromCard", "rowToCard",
              "rowMissionId", "rowMissionStepNumber", "rowCapturedAtUtc", "rowSampledAtUtc", "rowSampledOffsetMs")
    _write_json(directory / "events" / "index.json", [{k: e.get(k) for k in fields} for e in events])


def correct_and_report(directory, *args, **kwargs):
    with _report_lock, _task_lock(directory):
        event = update_event_cage(directory, *args, **kwargs)
        try:
            payload = build_report(directory)
        except Exception:
            logger.exception("校正已保存，报告待更新")
            return {"event": event, "reportPending": True}
        event = next(e for e in payload["events"] if e["eventId"] == event["eventId"])
        return {"event": event, "summary": payload["summary"], "reportPending": False}


# ------------------------------------------------------------------ 统计

def _camera_stats(directory: Path) -> dict[str, dict[str, int]]:
    stats: dict[str, dict[str, int]] = {}
    for cam_dir in sorted(p for p in directory.iterdir() if p.is_dir() and p.name.startswith("cam")):
        records_path = cam_dir / "inspection.json"
        payload = _read_json(records_path, {}) or {}
        records = payload.get("records") if isinstance(payload, Mapping) else None
        processed = int(payload.get("records_total") or len(records or []))
        detected = 0
        if isinstance(records, list):
            for record in records:
                if isinstance(record, Mapping) and record.get("detections"):
                    detected += 1
            processed = max(processed, len(records))
        stats[cam_dir.name] = {"processed": processed, "detected": detected, "missing": 0}
    return stats


def _views_of(event: Mapping[str, Any]) -> dict[str, str | None]:
    """下视角（触发奇数 cam）/ 上视角（同组偶数 cam）/ 编号机（cam05）。"""
    triggers = [str(item) for item in (event.get("triggerCameras") or [])]
    saved = [str(item) for item in (event.get("savedCameras") or [])]
    views = event.get("views") if isinstance(event.get("views"), Mapping) else {}
    lower = str(views.get("lower") or (triggers[0] if triggers else "")) or None
    upper = views.get("upper")
    if upper is None:
        for cam in saved + list((event.get("images") or {}).keys()):
            if cam not in {lower, "cam05"}:
                upper = cam
                break
    cage = str(views.get("cage") or "cam05")
    return {"lower": lower, "upper": str(upper) if upper else None, "cage": cage}


def _prepare_event(event: dict[str, Any]) -> dict[str, Any]:
    layer = str(event.get("layer") or layer_of((event.get("triggerCameras") or ["cam00"])[0]))
    event["layer"] = layer
    event["layerLabel"] = str(event.get("layerLabel") or LAYER_LABELS.get(layer, layer))
    event["views"] = _views_of(event)
    row = event.get("rowNo")
    row_is_valid = isinstance(row, int) and not isinstance(row, bool) and row > 0
    if row_is_valid and event.get("rowStatus") in (None, "ok"):
        event["rowStatus"] = "ok"
        event["rowLabel"] = f"第{row}排"
    else:
        event["rowNo"] = None
        event["rowStatus"] = "unverified"
        event["rowLabel"] = "排号待核对"
    detections = event.get("detections") or {}
    scores = []
    if isinstance(detections, Mapping):
        for items in detections.values():
            for det in items or []:
                if isinstance(det, Mapping):
                    scores.append(float(det.get("confidence") or 0))
    event["maxScore"] = round(max(scores), 3) if scores else None
    event["boxCount"] = len(scores)
    return event


# ------------------------------------------------------------------ 生成报告

def report_pdf_path(directory: Path) -> Path:
    return Path(directory) / "report" / "report.pdf"


def build_report(directory: Path, *, ocr: bool = True) -> dict[str, Any]:
    """读取任务目录，生成 report/report.pdf + report/report.json。ocr 参数保留兼容，已不使用。"""
    with _report_lock, _task_lock(directory):
        return _build_report(Path(directory))


def _build_report(directory):
    manifest = _read_json(directory / "task.json", {}) or {}
    events = list_events(directory)
    location_changed = False
    for event in events:
        if event.get("locationStatus") == "pending":
            path = directory / "events" / event["eventId"] / "event.json"
            if path.resolve().parent.parent != (directory / "events").resolve():
                raise ValueError("无效事件路径")
            if (path.parent / ".registration.json").exists():
                continue
            try:
                sync_location(directory, event)
            except Exception:
                logger.exception("笼位同步失败，保留待核实事件 %s", event["eventId"])
                continue
            _write_json(path, event)
            location_changed = True
    events = [_prepare_event(event) for event in events]
    stats = _camera_stats(directory)
    missing_rows: list[dict[str, str]] = []
    by_layer = {layer: 0 for layer in LAYER_LABELS}

    for event in events:
        event_id = str(event.get("eventId") or "")
        layer = str(event.get("layer") or "L0")
        if layer in by_layer:
            by_layer[layer] += 1
        missing = event.get("missingCameras") or {}
        if isinstance(missing, Mapping):
            for camera_id, reason in missing.items():
                key = str(camera_id)
                stats.setdefault(key, {"processed": 0, "detected": 0, "missing": 0})
                stats[key]["missing"] += 1
                missing_rows.append({
                    "eventId": event_id, "time": str(event.get("time") or ""),
                    "cameraId": key,
                    "reason": MISSING_REASON.get(str(reason), str(reason)),
                })

    generated_at = datetime.now(TZ).isoformat(timespec="seconds")
    numbered = [e for e in events if e.get("cageNumber") not in (None, "")]
    cages = sorted({str(e["cageNumber"]) for e in numbered})
    numbered_rows = [e for e in events if e.get("rowStatus") == "ok"]
    rows = sorted({int(e["rowNo"]) for e in numbered_rows})
    processed = manifest.get("processed", sum(row["processed"] for row in stats.values()))
    summary = {
        "events": len(events),
        "eventsWithRow": len(numbered_rows),
        "pendingRows": len(events) - len(numbered_rows),
        "rows": rows,
        "eventsWithCage": len(numbered),
        "pending": len(events) - len(numbered),
        "manual": sum(e.get("cageNumberSource") == "manual" for e in numbered),
        "automatic": sum(e.get("confirmation") == "multi_frame" for e in numbered),
        "unresolved": sum(not e.get("cageId") for e in events),
        "pendingLocations": sum(e.get("locationStatus") == "pending" for e in events),
        "imagesSkipped": manifest.get("imagesSkipped", 0),
        "streamGaps": manifest.get("streamGaps", {}),
        "uncoveredCameras": manifest.get("uncoveredCameras", []),
        "eventSaveErrors": manifest.get("eventSaveErrors", 0),
        "registerErrors": manifest.get("registerErrors", 0),
        "strategy": (manifest.get("profile") or {}).get("strategy"),
        "processed": processed, "state": manifest.get("state"),
        "fallbackFrames": manifest.get("fallbackFrames", 0), "missingPairs": manifest.get("missingPairs", 0),
        "missing": len(missing_rows),
        "cages": cages,
        "byLayer": by_layer,
    }
    payload = {
        "taskName": str(manifest.get("taskName") or directory.name),
        "taskRunId": str(manifest.get("taskRunId") or ""),
        "folder": directory.name,
        "capability": str(manifest.get("capability") or ""),
        "model": manifest.get("model") if isinstance(manifest.get("model"), Mapping) else {},
        "cageGate": manifest.get("cageGate") if isinstance(manifest.get("cageGate"), Mapping) else {},
        "saveStrategy": str(manifest.get("saveStrategy") or ("group" if events else "single")),
        "startedAt": manifest.get("startedAt"),
        "finishedAt": manifest.get("finishedAt"),
        "generatedAt": generated_at,
        **{k: manifest.get(k) for k in ("profile", "selectionCenterRange", "targetCenterRange",
                                        "detectCameras", "captureFps")},
        "summary": summary,
        "cameraStats": stats,
        "missing": missing_rows,
        "events": events,
    }
    report_dir = directory / "report"
    report_dir.mkdir(parents=True, exist_ok=True)
    pdf = report_dir / "report.tmp.pdf"
    _write_pdf(payload, directory, pdf)
    marker = report_dir / ".pending"
    if marker.exists() or location_changed:
        _rebuild_index(directory, events)
    marker.touch()
    _write_json(report_dir / "report.json", payload)
    pdf.replace(report_dir / "report.pdf")
    marker.unlink()
    return payload


# ------------------------------------------------------------------ PDF

def _register_font() -> str:
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    try:
        pdfmetrics.getFont(CJK_FONT)
    except Exception:  # noqa: BLE001 - 未注册则注册内置中文 CID 字体
        pdfmetrics.registerFont(UnicodeCIDFont(CJK_FONT))
    return CJK_FONT


def _write_pdf(payload: Mapping[str, Any], directory: Path, target: Path) -> None:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.lib.utils import ImageReader
    from reportlab.platypus import (Image, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table,
                                    TableStyle)

    font = _register_font()
    body = ParagraphStyle("body", fontName=font, fontSize=9, leading=13, textColor=colors.HexColor("#1f2937"))
    small = ParagraphStyle("small", fontName=font, fontSize=8, leading=11, textColor=colors.HexColor("#4b5563"))
    title = ParagraphStyle("title", fontName=font, fontSize=18, leading=24,
                           textColor=colors.HexColor("#0f172a"), spaceAfter=4)
    h2 = ParagraphStyle("h2", fontName=font, fontSize=12, leading=17,
                        textColor=colors.HexColor("#0f172a"), spaceBefore=8, spaceAfter=4)
    cell = ParagraphStyle("cell", fontName=font, fontSize=8, leading=11)
    cell_center = ParagraphStyle("cell_center", parent=cell, alignment=TA_CENTER)
    head = ParagraphStyle("head", fontName=font, fontSize=8, leading=11, textColor=colors.white)
    head_center = ParagraphStyle("head_center", parent=head, alignment=TA_CENTER)

    teal = colors.HexColor("#0f766e")
    dark = colors.HexColor("#0b3b38")
    light = colors.HexColor("#e6f4f1")
    border = colors.HexColor("#cbd5e1")

    def esc(value: Any) -> str:
        text = "" if value is None else str(value)
        return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    def P(text: str, style=body):
        return Paragraph(text, style)

    def fmt_time(value: Any) -> str:
        text = str(value or "")
        if "T" in text:
            return text.replace("T", " ")[:19]
        return text or "—"

    def fmt_score(value: Any) -> str:
        return "—" if value is None else f"{float(value) * 100:.1f}%"

    def add_image(path: Path, max_w: float, max_h: float):
        try:
            if not path.is_file():
                return None
            info = ImageReader(str(path))
            width, height = info.getSize()
            if not width or not height:
                return None
            scale = min(max_w / width, max_h / height)
            return Image(str(path), width=width * scale, height=height * scale)
        except Exception:  # noqa: BLE001 - 单张图损坏不影响整份报告
            return None

    story: list[Any] = []
    summary = payload.get("summary") or {}
    events = payload.get("events") or []
    model = payload.get("model") or {}
    gate = payload.get("cageGate") or {}
    profile = payload.get("profile") or {}

    def band(value):
        if isinstance(value, (list, tuple)) and len(value) == 2:
            return f"{value[0]:.1%}～{value[1]:.1%}"
        return "未记录"

    # ---------------- 汇总页 ----------------
    story.append(P("巡检机器人", small))
    story.append(P("死鸡巡检报告", title))
    story.append(P("下视角专项 / 整段巡检 · 模型疑似结果，需人工复核", small))
    story.append(Spacer(1, 4 * mm))
    story.append(P("疑似死鸡位置汇总", h2))
    mode_line = (f"观察 {band(gate.get('centerRange'))}　选帧 {band(payload.get('selectionCenterRange'))}"
                 f"　目标框 {band(payload.get('targetCenterRange'))}")
    meta_lines = [
        f"采集批次：{esc(payload.get('folder'))}　{mode_line}",
        f"检测模型：{esc(model.get('displayName') or payload.get('capability') or '—')}　"
        f"conf={esc(model.get('conf'))}　imgsz={esc(model.get('imgsz'))}",
        f"开始：{esc(fmt_time(payload.get('startedAt')))}　结束：{esc(fmt_time(payload.get('finishedAt')))}　"
        f"生成：{esc(fmt_time(payload.get('generatedAt')))}",
    ]
    story.append(P("<br/>".join(meta_lines), small))
    story.append(Spacer(1, 3 * mm))

    band_values = [
        ("合并后疑似事件", summary.get("events", 0)),
        ("第1层", (summary.get("byLayer") or {}).get("L1", 0)),
        ("第2层", (summary.get("byLayer") or {}).get("L2", 0)),
        ("第3层", (summary.get("byLayer") or {}).get("L3", 0)),
        ("第4层", (summary.get("byLayer") or {}).get("L4", 0)),
        ("待核实", summary.get("pending", 0)),
    ]
    band = Table(
        [[P(f'<font color="#ffffff" size="8">{esc(name)}</font>', cell_center) for name, _ in band_values],
         [P(f'<font color="#ffffff" size="16">{esc(value)}</font>', cell_center) for _, value in band_values]],
        colWidths=[90] * 6,
    )
    band.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), dark),
        ("BOX", (0, 0), (-1, -1), 0.5, dark),
        ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#115e59")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    story.append(band)
    story.append(Spacer(1, 4 * mm))

    story.append(P("位置清单", h2))
    table_data = [[
        P("编号", head_center), P("排号 / 层位 / 笼号", head), P("取证时间", head),
        P("触发框", head_center), P("最高分", head_center), P("层位说明", head), P("证据页", head_center),
    ]]
    for index, event in enumerate(events, start=1):
        layer_label = str(event.get("layerLabel") or LAYER_LABELS.get(str(event.get("layer")), "—"))
        cage = event.get("cageNumber")
        cage_text = f"{esc(cage)}号笼" if cage not in (None, "") else "待核实"
        row_text = esc(event.get("rowLabel") or "排号待核对")
        trigger = "、".join(event.get("triggerCameras") or []) or "—"
        table_data.append([
            P(f"{index:03d}", cell_center),
            P(f"{row_text}　{esc(layer_label)}　{cage_text}", cell),
            P(esc(fmt_time(event.get("time"))), cell),
            P(str(event.get("boxCount") if event.get("boxCount") is not None else "—"), cell_center),
            P(esc(fmt_score(event.get("maxScore"))), cell_center),
            P(f"触发 {esc(trigger)}", cell),
            P(f"{index + 1} 页", cell_center),
        ])
    if len(table_data) == 1:
        table_data.append([P("本次任务没有成组检测事件", cell)] + [""] * 6)
    pos_table = Table(table_data, colWidths=[32, 128, 92, 46, 52, 96, 46], repeatRows=1)
    pos_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), teal),
        ("GRID", (0, 0), (-1, -1), 0.4, border),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, light]),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    story.append(pos_table)
    story.append(Spacer(1, 3 * mm))

    coverage = "未检测或缺少处理记录" if not summary["processed"] else f"已处理 {summary['processed']} 帧"
    if summary.get("strategy") == "shadow":
        coverage += "（旁路记录，不生成正式事件）"
    scope = (f"{coverage}，未覆盖通道 {esc('、'.join(summary['uncoveredCameras']) or '无记录')}，"
             f"保存失败 {summary['eventSaveErrors']}，登记失败 {summary['registerErrors']}，备用检测提交 {summary['fallbackFrames']} 帧，缺配 {summary['missingPairs']} 次。"
             f"检测相机 {esc('、'.join(payload.get('detectCameras') or []) or '未记录')}，"
             f"编号相机 {esc(gate.get('camera') or '未记录')}，"
             f"配置采样 {esc(payload.get('captureFps') or '未记录')} 帧/秒，"
             f"读号 {esc(profile.get('ocrFps') or '未记录')} 帧/秒，"
             f"合并间隔 {esc(profile.get('mergeGapSeconds') or '未记录')} 秒。"
             f"跳过保存 {summary['imagesSkipped']}，断流区间 {sum(summary['streamGaps'].values())} 段，"
             f"笼位同步待重试 {summary['pendingLocations']}。"
             f"多帧确认 {summary['automatic']}，人工确认 {summary['manual']}，编号待核实 {summary['pending']}，"
             f"笼位待核实 {summary['unresolved']}。排号已匹配 {summary.get('eventsWithRow', 0)} 条，"
             f"排号待核对 {summary.get('pendingRows', 0)} 条。事件数不代表确认死亡只数。")
    story.append(P(scope, small))
    story.append(Spacer(1, 4 * mm))

    story.append(P("每路相机统计", h2))
    stats = payload.get("cameraStats") or {}
    stat_rows = [[P("相机", head_center), P("处理帧", head_center), P("检出帧", head_center), P("缺帧", head_center)]]
    for cam, data in sorted(stats.items()):
        stat_rows.append([P(esc(cam), cell_center), P(str(int(data.get("processed") or 0)), cell_center),
                          P(str(int(data.get("detected") or 0)), cell_center),
                          P(str(int(data.get("missing") or 0)), cell_center)])
    stat_table = Table(stat_rows, colWidths=[90, 90, 90, 90], repeatRows=1)
    stat_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), teal),
        ("GRID", (0, 0), (-1, -1), 0.4, border),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    story.append(stat_table)
    story.append(Spacer(1, 3 * mm))

    story.append(P("缺失说明", h2))
    missing_rows = payload.get("missing") or []
    if missing_rows:
        miss_data = [[P("时间", head), P("事件", head), P("相机", head_center), P("原因", head)]]
        for row in missing_rows:
            miss_data.append([P(esc(fmt_time(row.get("time"))), cell), P(esc(row.get("eventId")), cell),
                              P(esc(row.get("cameraId")), cell_center), P(esc(row.get("reason")), cell)])
        miss_table = Table(miss_data, colWidths=[120, 170, 60, 140], repeatRows=1)
        miss_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), teal),
            ("GRID", (0, 0), (-1, -1), 0.4, border),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ]))
        story.append(miss_table)
    else:
        story.append(P("无缺失事件。", small))
    story.append(Spacer(1, 3 * mm))
    story.append(P(f"报告生成时间：{esc(fmt_time(payload.get('generatedAt')))}", small))

    # ---------------- 证据页 ----------------
    for index, event in enumerate(events, start=1):
        story.append(PageBreak())
        layer_label = str(event.get("layerLabel") or LAYER_LABELS.get(str(event.get("layer")), "—"))
        cage = event.get("cageNumber")
        cage_text = f"{esc(cage)}号笼" if cage not in (None, "") else "待核实"
        row_text = esc(event.get("rowLabel") or "排号待核对")
        story.append(P(f"#{index:03d}　{row_text}　{esc(layer_label)}　{cage_text}", title))
        trigger = "、".join(event.get("triggerCameras") or []) or "—"
        method = ("编号待核实" if cage in (None, "") else "人工校正" if event.get("cageNumberSource") == "manual"
                  else "多帧确认" if event.get("confirmation") == "multi_frame" else "历史识别")
        if not event.get("cageId"):
            method += " · 位置待核实"
        else:
            method += " · 笼位 " + str(event["cageId"])
        if event.get("rowStatus") == "ok":
            route = f"{event.get('rowFromCard')}→{event.get('rowToCard')}"
            step = event.get("rowMissionStepNumber")
            method += f" · 路段 {route} · 步骤 {step if step is not None else '—'}"
        else:
            method += f" · 排号待核对（{event.get('rowReviewReason') or '未匹配到有效底盘状态'}）"
        story.append(P(f"{esc(method)} · 取证 {esc(fmt_time(event.get('time')))} · 触发 {esc(trigger)} · "
                       f"合并命中 {event.get('mergedHits') or 1} 次 · 最高分 {esc(fmt_score(event.get('maxScore')))}",
                       small))
        story.append(Spacer(1, 2 * mm))

        views = event.get("views") or {}
        lower = views.get("lower")
        upper = views.get("upper")
        cage_cam = views.get("cage") or "cam05"
        images = event.get("images") or {}
        event_dir = directory / "events" / str(event.get("eventId") or "")
        detections = event.get("detections") or {}
        lower_score = None
        if isinstance(detections, Mapping) and lower in detections:
            items = detections.get(lower) or []
            if items:
                lower_score = max(float(item.get("confidence") or 0) for item in items)

        def image_cell(camera_id: str | None, caption: str):
            if not camera_id:
                return P("（无该视角图像）", small)
            filename = images.get(camera_id) if isinstance(images, Mapping) else None
            if not filename:
                return P(f"{esc(camera_id)} {esc(caption)}<br/>（缺失）", small)
            flow = add_image(event_dir / str(filename), 250, 190)
            if flow is None:
                return P(f"{esc(camera_id)} {esc(caption)}<br/>（图片无法读取）", small)
            return [flow, Spacer(1, 1.5 * mm), P(f"{esc(camera_id)} {esc(caption)}", small)]

        lower_caption = f"下视角（检测框 {fmt_score(lower_score)}）"
        right_cell = image_cell(upper, "上视角（对照，无框）")
        grid = Table([[image_cell(lower, lower_caption), right_cell]], colWidths=[265, 265])
        grid.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("BOX", (0, 0), (-1, -1), 0.4, border),
            ("INNERGRID", (0, 0), (-1, -1), 0.4, border),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("TOPPADDING", (0, 0), (-1, -1), 6),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ]))
        story.append(grid)
        story.append(Spacer(1, 3 * mm))

        cage_filename = event.get("cageImage") or images.get(cage_cam)
        cage_flow = add_image(event_dir / str(cage_filename), 360, 230) if cage_filename else None
        if cage_flow is not None:
            span = event.get("referenceSpan")
            if span and len(span) == 2:
                try:
                    from io import BytesIO
                    from PIL import Image as Raster
                    source = event_dir / str(cage_filename)
                    if source.resolve().parent != event_dir.resolve():
                        raise ValueError("无效图片")
                    with Raster.open(source) as raw:
                        roi = (payload.get("cageGate") or {}).get("roi") or [0, 0, 1, .26]
                        crop = raw.crop((max(0, int(span[0])-16), int(roi[1]*raw.height),
                                         min(raw.width, int(span[1])+16), int(roi[3]*raw.height)))
                        buf = BytesIO()
                        crop.save(buf, format="PNG")
                        buf.seek(0)
                        scale = min(210 / crop.width, 76 / crop.height)
                        story.append(Image(buf, crop.width * scale, crop.height * scale))
                except (OSError, ValueError, TypeError, ZeroDivisionError):
                    logger.warning("编号局部图不可用 %s", event.get("eventId"))
            story.append(P(f"{esc(cage_cam)} 同步笼号画面（{esc(cage_text)}）", small))
            story.append(Spacer(1, 1.5 * mm))
            story.append(cage_flow)
        else:
            story.append(P(f"{esc(cage_cam)} 同步笼号画面：（缺失）", small))

        missing = event.get("missingCameras") or {}
        if missing:
            story.append(Spacer(1, 2 * mm))
            story.append(P("缺失：" + "；".join(
                f"{esc(cam)} {esc(MISSING_REASON.get(str(reason), str(reason)))}"
                for cam, reason in missing.items()), small))

    doc = SimpleDocTemplate(
        str(target), pagesize=A4,
        leftMargin=30, rightMargin=30, topMargin=28, bottomMargin=28,
        title=f"巡检报告 - {payload.get('taskName')}", author="巡检机器人",
    )
    doc.build(story)
