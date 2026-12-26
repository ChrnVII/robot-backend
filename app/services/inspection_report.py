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
            "hasReport": (directory / "report" / "report.pdf").is_file(),
            "mtime": directory.stat().st_mtime,
        })
    return items


# ------------------------------------------------------------------ 事件读写

def place_label(event: Mapping[str, Any]) -> str:
    """层位 + 位置（底层排号/笼号）：第1层　第7排·08号笼；排号待核对/笼号待核实。"""
    layer = str(event.get("layerLabel") or LAYER_LABELS.get(str(event.get("layer")), "—"))
    cage = event.get("cageNumber")
    if cage not in (None, ""):
        digits = str(cage).strip()
        cage_text = f"{int(digits):02d}号笼" if digits.isdigit() else f"{cage}号笼"
    else:
        cage_text = "笼号待核实"
    if event.get("chassis") is None and event.get("rowNo") is None:
        return f"{layer}　{cage_text}"
    row = event.get("rowNo")
    row_text = f"第 {row} 排" if row not in (None, "") else "排号待核对"
    return f"{layer}　{row_text} · {cage_text}"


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


def update_event_cage(directory: Path, event_id: str, cage_number: str) -> dict[str, Any]:
    event_dir = directory / "events" / str(event_id)
    if not (event_dir / "event.json").is_file():
        raise FileNotFoundError("事件不存在")
    payload = _read_json(event_dir / "event.json", {}) or {}
    payload["cageNumber"] = cage_number or None
    payload["cageNumberSource"] = "manual" if cage_number else None
    if cage_number:
        payload["method"] = "手工校正"
    (event_dir / "event.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    index_path = directory / "events" / "index.json"
    index = _read_json(index_path, []) or []
    if isinstance(index, list):
        for item in index:
            if isinstance(item, dict) and str(item.get("eventId")) == str(event_id):
                item["cageNumber"] = cage_number or None
        index_path.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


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
    directory = Path(directory)
    manifest = _read_json(directory / "task.json", {}) or {}
    events = [_prepare_event(event) for event in list_events(directory)]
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
    cages = sorted({str(e["cageNumber"]) for e in events if e.get("cageNumber")})
    summary = {
        "events": len(events),
        "eventsWithCage": sum(1 for e in events if e.get("cageNumber")),
        "pending": sum(1 for e in events if not e.get("cageNumber")),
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
        "summary": summary,
        "cameraStats": stats,
        "missing": missing_rows,
        "events": events,
    }
    report_dir = directory / "report"
    report_dir.mkdir(parents=True, exist_ok=True)
    (report_dir / "report.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    _write_pdf(payload, directory, report_dir / "report.pdf")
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
    center_range = gate.get("centerRange") or [0.38, 0.62]

    # ---------------- 汇总页 ----------------
    story.append(P("巡检机器人", small))
    story.append(P("死鸡巡检报告", title))
    story.append(P("下视角专项 / 整段巡检 · 模型疑似结果，需人工复核", small))
    story.append(Spacer(1, 4 * mm))
    story.append(P("疑似死鸡位置汇总", h2))
    mode_line = (f"cam1/3/5/7 检测，cam5 编号，框中心 {center_range[0]:.0%}～{center_range[1]:.0%}")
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
        P("编号", head_center), P("层位与笼号", head), P("取证时间", head),
        P("触发框", head_center), P("最高分", head_center), P("层位说明", head), P("证据页", head_center),
    ]]
    for index, event in enumerate(events, start=1):
        layer_label = str(event.get("layerLabel") or LAYER_LABELS.get(str(event.get("layer")), "—"))
        cage = event.get("cageNumber")
        cage_text = f"{esc(cage)}号笼" if cage not in (None, "") else "待核实"
        trigger = "、".join(event.get("triggerCameras") or []) or "—"
        table_data.append([
            P(f"{index:03d}", cell_center),
            P(esc(place_label(event)) if (event.get("chassis") is not None or event.get("rowNo") is not None)
              else f"{esc(layer_label)}　{cage_text}", cell),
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

    scope = (f"统计口径：{esc(model.get('displayName') or payload.get('capability') or '—')} / "
             f"输入长边 {esc(model.get('imgsz') or '—')} px / 2 帧/秒 / 触发阈值 "
             f"{float(model.get('conf') or 0):.2f} / 同层同笼连续命中合并（允许间隔 7.36 秒）。"
             f"cam5 编号中心在画宽 {center_range[0]:.1%} 至 {center_range[1]:.1%} 且目标框中心同范围时才检测；"
             f"事件数不代表确认死亡只数。")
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
        if event.get("chassis") is not None or event.get("rowNo") is not None:
            story.append(P(f"#{index:03d}　{esc(place_label(event))}", title))
        else:
            story.append(P(f"#{index:03d}　{esc(layer_label)}　{cage_text}", title))
        trigger = "、".join(event.get("triggerCameras") or []) or "—"
        method = str(event.get("method") or ("居中识别" if event.get("cageNumber") else "编号待核实"))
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

        cage_filename = images.get(cage_cam) if isinstance(images, Mapping) else None
        cage_flow = add_image(event_dir / str(cage_filename), 360, 230) if cage_filename else None
        if cage_flow is not None:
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
