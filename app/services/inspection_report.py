"""巡检报告：读取任务目录 → 单文件 HTML（图片内嵌）+ report.json。

只依赖标准库，不 import robot_core（服务层边界）。OCR 为可选依赖：
装了 ``rapidocr_onnxruntime`` 就对 cam05 编号图识别笼号，没装则留空由人工校正。
"""

from __future__ import annotations

import base64
import html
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
            "hasReport": (directory / "report" / "report.html").is_file(),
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


def update_event_cage(directory: Path, event_id: str, cage_number: str) -> dict[str, Any]:
    event_dir = directory / "events" / str(event_id)
    if not (event_dir / "event.json").is_file():
        raise FileNotFoundError("事件不存在")
    payload = _read_json(event_dir / "event.json", {}) or {}
    payload["cageNumber"] = cage_number or None
    payload["cageNumberSource"] = "manual" if cage_number else None
    (event_dir / "event.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    # 同步 events/index.json
    index_path = directory / "events" / "index.json"
    index = _read_json(index_path, []) or []
    if isinstance(index, list):
        for item in index:
            if isinstance(item, dict) and str(item.get("eventId")) == str(event_id):
                item["cageNumber"] = cage_number or None
        index_path.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


# ------------------------------------------------------------------ OCR（可选）

def ocr_cage_number(image_path: Path) -> tuple[str | None, str | None]:
    """识别编号图（cam05）里的笼号文字；未安装 OCR 依赖时返回 (None, None)。"""
    try:
        from rapidocr_onnxruntime import RapidOCR  # type: ignore
    except ImportError:
        return None, None
    except Exception:  # noqa: BLE001
        return None, None
    if not Path(image_path).is_file():
        return None, None
    try:
        engine = RapidOCR()
        result, _ = engine(str(image_path))
    except Exception as error:  # noqa: BLE001
        logger.warning("笼号 OCR 失败 %s: %s", image_path, error)
        return None, None
    texts = []
    for row in result or []:
        if isinstance(row, (list, tuple)) and len(row) >= 2 and row[1]:
            texts.append(str(row[1]).strip())
    text = " ".join(item for item in texts if item).strip()
    return (text or None), "ocr" if text else None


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


def _image_data_uri(path: Path) -> str | None:
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    return "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii")


# ------------------------------------------------------------------ 生成报告

def build_report(directory: Path, *, ocr: bool = True) -> dict[str, Any]:
    directory = Path(directory)
    manifest = _read_json(directory / "task.json", {}) or {}
    events = list_events(directory)
    stats = _camera_stats(directory)
    missing_rows: list[dict[str, str]] = []

    for event in events:
        event_id = str(event.get("eventId") or "")
        missing = event.get("missingCameras") or {}
        if isinstance(missing, Mapping):
            for camera_id, reason in missing.items():
                stats.setdefault(str(camera_id), {"processed": 0, "detected": 0, "missing": 0})
                stats[str(camera_id)]["missing"] += 1
                missing_rows.append({
                    "eventId": event_id, "time": str(event.get("time") or ""),
                    "cameraId": str(camera_id),
                    "reason": MISSING_REASON.get(str(reason), str(reason)),
                })
        images = event.get("images") or {}
        if ocr and isinstance(images, Mapping) and images.get("cam05"):
            if not event.get("cageNumber"):
                number, source = ocr_cage_number(directory / "events" / event_id / str(images["cam05"]))
                if number:
                    event["cageNumber"] = number
                    event["cageNumberSource"] = source
                    try:
                        stored = _read_json(directory / "events" / event_id / "event.json", {}) or {}
                        stored["cageNumber"] = number
                        stored["cageNumberSource"] = source
                        (directory / "events" / event_id / "event.json").write_text(
                            json.dumps(stored, ensure_ascii=False, indent=2), encoding="utf-8")
                    except OSError:
                        pass

    generated_at = datetime.now(TZ).isoformat(timespec="seconds")
    summary = {
        "events": len(events),
        "eventsWithCage": sum(1 for e in events if e.get("cageNumber")),
        "missing": len(missing_rows),
        "cages": sorted({str(e["cageNumber"]) for e in events if e.get("cageNumber")}),
    }
    payload = {
        "taskName": str(manifest.get("taskName") or directory.name),
        "taskRunId": str(manifest.get("taskRunId") or ""),
        "folder": directory.name,
        "capability": str(manifest.get("capability") or ""),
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
    (report_dir / "report.html").write_text(render_html(payload, directory), encoding="utf-8")
    return payload


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def render_html(payload: Mapping[str, Any], directory: Path) -> str:
    summary = payload.get("summary") or {}
    stats = payload.get("cameraStats") or {}
    events = payload.get("events") or []
    missing_rows = payload.get("missing") or []

    stat_rows = "".join(
        f"<tr><td>{_esc(cam)}</td><td>{int(data.get('processed') or 0)}</td>"
        f"<td>{int(data.get('detected') or 0)}</td><td>{int(data.get('missing') or 0)}</td></tr>"
        for cam, data in sorted(stats.items())
    )
    missing_html = ""
    if missing_rows:
        rows = "".join(
            f"<tr><td>{_esc(row.get('time'))}</td><td>{_esc(row.get('eventId'))}</td>"
            f"<td>{_esc(row.get('cameraId'))}</td><td>{_esc(row.get('reason'))}</td></tr>"
            for row in missing_rows
        )
        missing_html = f"""
    <h2>缺失说明</h2>
    <table><thead><tr><th>时间</th><th>事件</th><th>相机</th><th>原因</th></tr></thead>
    <tbody>{rows}</tbody></table>
"""

    blocks: list[str] = []
    for event in events:
        event_id = str(event.get("eventId") or "")
        cage = event.get("cageNumber") or "（未识别，可在检测页报告弹窗手改）"
        detection_lines = []
        detections = event.get("detections") or {}
        for cam, items in sorted(detections.items()):
            for det in items or []:
                detection_lines.append(
                    f"<li>{_esc(cam)} · {_esc(det.get('label'))} · 置信度 "
                    f"{float(det.get('confidence') or 0):.2f}</li>")
        images_html = []
        images = event.get("images") or {}
        for cam, filename in sorted(images.items()):
            uri = _image_data_uri(directory / "events" / event_id / str(filename))
            if uri is None:
                continue
            caption = f"{cam} 结果图" + ("（编号图）" if cam == "cam05" else "")
            images_html.append(
                f"<figure><img src='{uri}' alt='{_esc(cam)}'/>"
                f"<figcaption>{_esc(caption)}</figcaption></figure>")
        blocks.append(f"""
    <section class="event">
      <h3>{_esc(event.get('time'))} · 笼号：<strong>{_esc(cage)}</strong></h3>
      <p>触发相机：{_esc(', '.join(event.get('triggerCameras') or []))}　
         保存相机：{_esc(', '.join(event.get('savedCameras') or []))}
         {('　缺失：' + _esc(json.dumps(event.get('missingCameras'), ensure_ascii=False))) if event.get('missingCameras') else ''}</p>
      <ul>{''.join(detection_lines)}</ul>
      <div class="images">{''.join(images_html)}</div>
    </section>""")

    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"/>
<title>巡检报告 - {_esc(payload.get('taskName'))}</title>
<style>
 body {{ font-family: -apple-system, "Microsoft YaHei", sans-serif; margin: 24px; color: #1f2937; }}
 h1 {{ font-size: 22px; }} h2 {{ font-size: 17px; margin-top: 24px; border-left: 4px solid #2563eb; padding-left: 8px; }}
 table {{ border-collapse: collapse; width: 100%; margin: 8px 0 16px; font-size: 13px; }}
 th, td {{ border: 1px solid #d1d5db; padding: 6px 8px; text-align: left; }}
 th {{ background: #f3f4f6; }}
 .meta div {{ margin: 2px 0; font-size: 13px; }}
 .event {{ border: 1px solid #e5e7eb; border-radius: 8px; padding: 12px 16px; margin: 14px 0; }}
 .event h3 {{ margin: 0 0 6px; font-size: 15px; }}
 .images {{ display: flex; flex-wrap: wrap; gap: 12px; }}
 figure {{ margin: 0; width: 300px; }}
 figure img {{ width: 100%; border: 1px solid #d1d5db; border-radius: 4px; }}
 figcaption {{ font-size: 12px; color: #6b7280; margin-top: 4px; }}
</style></head><body>
<h1>巡检报告 · {_esc(payload.get('taskName'))}</h1>
<div class="meta">
  <div>任务 ID：{_esc(payload.get('taskRunId'))}</div>
  <div>任务文件夹：{_esc(payload.get('folder'))}</div>
  <div>检测模型：{_esc(payload.get('capability'))}</div>
  <div>开始时间：{_esc(payload.get('startedAt') or '—')}　结束时间：{_esc(payload.get('finishedAt') or '—')}</div>
  <div>报告生成时间：{_esc(payload.get('generatedAt'))}</div>
</div>

<h2>汇总</h2>
<table><tbody>
  <tr><th>事件总数</th><td>{int(summary.get('events') or 0)}</td>
      <th>识别到笼号的事件</th><td>{int(summary.get('eventsWithCage') or 0)}</td></tr>
  <tr><th>缺失图次数</th><td>{int(summary.get('missing') or 0)}</td>
      <th>涉及笼号</th><td>{_esc('、'.join(summary.get('cages') or []) or '—')}</td></tr>
</tbody></table>

<h2>每路相机统计</h2>
<table><thead><tr><th>相机</th><th>处理帧</th><th>检出帧</th><th>缺帧</th></tr></thead>
<tbody>{stat_rows or '<tr><td colspan="4">暂无数据</td></tr>'}</tbody></table>

{missing_html}

<h2>事件明细（共 {len(events)} 条）</h2>
{''.join(blocks) or '<p>本次任务没有成组检测事件。</p>'}

<p style="margin-top:28px;color:#6b7280;font-size:12px">生成时间：{_esc(payload.get('generatedAt'))}</p>
</body></html>
"""
