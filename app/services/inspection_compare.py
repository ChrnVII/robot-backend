"""双模型巡检对比（方式 A）：两个已完成任务分别跑不同模型，按事件做统计对比。

只依赖标准库（服务层边界，不 import robot_core）。两次任务帧不同，因此只做
统计/定性对比：事件数、按层分布、类别分布、平均/最高置信度、每路处理/检出、
笼号差异，以及按时间顺序并排展示两任务的事件图。
"""

from __future__ import annotations

import hashlib
import html
import json
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import quote
from zoneinfo import ZoneInfo

from .inspection_report import _camera_stats, _read_json, list_events, resolve_task_folder

TZ = ZoneInfo("Asia/Shanghai")

#: 新编号分层：1-2 第1层、3-4 第2层、5-6 第3层、7-8 第4层。
CAMERA_LAYERS = {
    "cam01": "L1", "cam02": "L1",
    "cam03": "L2", "cam04": "L2",
    "cam05": "L3", "cam06": "L3",
    "cam07": "L4", "cam08": "L4",
}
LAYER_LABELS = {
    "L1": "第1层（cam01/cam02）",
    "L2": "第2层（cam03/cam04）",
    "L3": "第3层（cam05/cam06）",
    "L4": "第4层（cam07/cam08）",
}
IMAGE_EVENT_ROUTE = "/api/v1/inspections/tasks/{folder}/events/{event_id}/images/{filename}"


def comparison_output_dir(cams_root: Path, folder_a: str, folder_b: str) -> Path:
    """对比产物放在 data/reports/compare/<hash>/，不污染 data/cams 任务列表。"""
    digest = hashlib.sha1(f"{folder_a}|{folder_b}".encode("utf-8")).hexdigest()[:12]
    return Path(cams_root).resolve().parent / "reports" / "compare" / digest


def _detections_summary(event: Mapping[str, Any]) -> tuple[list[dict[str, Any]], set[str]]:
    """把事件里的 detections 摊平成行，并返回命中的层集合。"""
    rows: list[dict[str, Any]] = []
    layers: set[str] = set()
    detections = event.get("detections") or {}
    if isinstance(detections, Mapping):
        for camera_id, items in sorted(detections.items()):
            camera = str(camera_id)
            if not items:
                continue
            layer = CAMERA_LAYERS.get(camera)
            if layer:
                layers.add(layer)
            for det in items or []:
                if not isinstance(det, Mapping):
                    continue
                rows.append({
                    "cameraId": camera,
                    "label": str(det.get("label") or "unknown"),
                    "confidence": float(det.get("confidence") or 0),
                })
    for camera_id in event.get("triggerCameras") or []:
        layer = CAMERA_LAYERS.get(str(camera_id))
        if layer:
            layers.add(layer)
    return rows, layers


def summarize_task(directory: Path) -> dict[str, Any]:
    directory = Path(directory)
    manifest = _read_json(directory / "task.json", {}) or {}
    events = list_events(directory)
    stats = _camera_stats(directory)

    class_counts: Counter[str] = Counter()
    confidences: list[float] = []
    layer_events = {layer: 0 for layer in LAYER_LABELS}
    layer_cameras: dict[str, Counter[str]] = {layer: Counter() for layer in LAYER_LABELS}
    missing_total = 0

    for event in events:
        missing = event.get("missingCameras") or {}
        if isinstance(missing, Mapping):
            for camera_id in missing:
                key = str(camera_id)
                stats.setdefault(key, {"processed": 0, "detected": 0, "missing": 0})
                stats[key]["missing"] += 1
                missing_total += 1
        rows, layers = _detections_summary(event)
        for row in rows:
            class_counts[row["label"]] += 1
            confidences.append(row["confidence"])
            layer = CAMERA_LAYERS.get(row["cameraId"])
            if layer:
                layer_cameras[layer][row["cameraId"]] += 1
        for layer in layers:
            layer_events[layer] += 1

    model = manifest.get("model") if isinstance(manifest.get("model"), Mapping) else {}
    by_layer = []
    for layer in sorted(LAYER_LABELS):
        by_layer.append({
            "layer": layer,
            "label": LAYER_LABELS[layer],
            "events": layer_events[layer],
            "cameras": dict(sorted(layer_cameras[layer].items())),
            "detections": sum(layer_cameras[layer].values()),
        })

    return {
        "folder": directory.name,
        "taskName": str(manifest.get("taskName") or directory.name),
        "taskRunId": str(manifest.get("taskRunId") or ""),
        "capability": str(manifest.get("capability") or ""),
        "model": dict(model),
        "startedAt": manifest.get("startedAt"),
        "finishedAt": manifest.get("finishedAt"),
        "events": len(events),
        "eventsWithCage": sum(1 for e in events if e.get("cageNumber")),
        "missing": missing_total,
        "cages": sorted({str(e["cageNumber"]) for e in events if e.get("cageNumber")}),
        "classes": dict(sorted(class_counts.items())),
        "detections": sum(class_counts.values()),
        "avgConfidence": round(sum(confidences) / len(confidences), 3) if confidences else None,
        "maxConfidence": round(max(confidences), 3) if confidences else None,
        "layers": by_layer,
        "cameraStats": stats,
        "totalProcessed": sum(int(v.get("processed") or 0) for v in stats.values()),
        "totalDetected": sum(int(v.get("detected") or 0) for v in stats.values()),
    }


def _event_cards(directory: Path, folder: str) -> list[dict[str, Any]]:
    cards: list[dict[str, Any]] = []
    for event in list_events(directory):
        event_id = str(event.get("eventId") or "")
        rows, layers = _detections_summary(event)
        images = []
        raw_images = event.get("images") or {}
        if isinstance(raw_images, Mapping):
            for camera_id, filename in sorted(raw_images.items()):
                images.append({
                    "cameraId": str(camera_id),
                    "url": IMAGE_EVENT_ROUTE.format(
                        folder=quote(folder, safe=""),
                        event_id=quote(event_id, safe=""),
                        filename=quote(str(filename), safe=""),
                    ),
                })
        cards.append({
            "eventId": event_id,
            "time": str(event.get("time") or ""),
            "cageNumber": event.get("cageNumber"),
            "triggerCameras": list(event.get("triggerCameras") or []),
            "savedCameras": list(event.get("savedCameras") or []),
            "layers": sorted(layers),
            "detections": rows,
            "images": images,
        })
    return cards


def build_comparison(cams_root: Path, folder_a: str, folder_b: str) -> dict[str, Any]:
    directory_a = resolve_task_folder(cams_root, folder_a)
    directory_b = resolve_task_folder(cams_root, folder_b)
    summary_a = summarize_task(directory_a)
    summary_b = summarize_task(directory_b)
    events_a = _event_cards(directory_a, directory_a.name)
    events_b = _event_cards(directory_b, directory_b.name)

    class_labels = sorted(set(summary_a["classes"]) | set(summary_b["classes"]))
    class_rows = [
        {
            "label": label,
            "a": int(summary_a["classes"].get(label, 0)),
            "b": int(summary_b["classes"].get(label, 0)),
        }
        for label in class_labels
    ]

    layer_rows = []
    for index, layer in enumerate(sorted(LAYER_LABELS)):
        item_a = summary_a["layers"][index]
        item_b = summary_b["layers"][index]
        layer_rows.append({
            "layer": layer,
            "label": LAYER_LABELS[layer],
            "a": {"events": item_a["events"], "detections": item_a["detections"], "cameras": item_a["cameras"]},
            "b": {"events": item_b["events"], "detections": item_b["detections"], "cameras": item_b["cameras"]},
        })

    cages_a, cages_b = set(summary_a["cages"]), set(summary_b["cages"])
    payload: dict[str, Any] = {
        "generatedAt": datetime.now(TZ).isoformat(timespec="seconds"),
        "tasks": [summary_a, summary_b],
        "classes": class_rows,
        "layers": layer_rows,
        "cages": {
            "both": sorted(cages_a & cages_b),
            "onlyA": sorted(cages_a - cages_b),
            "onlyB": sorted(cages_b - cages_a),
        },
        "events": {"a": events_a, "b": events_b},
    }

    output_dir = comparison_output_dir(cams_root, folder_a, folder_b)
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "compare.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    (output_dir / "compare.html").write_text(render_html(payload), encoding="utf-8")
    return payload


# ------------------------------------------------------------------ HTML

def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def _num(value: Any, digits: int = 0) -> str:
    if value is None:
        return "—"
    if digits:
        return f"{float(value):.{digits}f}"
    return str(int(value))


def _delta(a: Any, b: Any, digits: int = 0) -> str:
    if a is None or b is None:
        return "—"
    diff = float(b) - float(a)
    sign = "+" if diff > 0 else ""
    return f"{sign}{diff:.{digits}f}" if digits else f"{sign}{int(diff)}"


def _model_brief(task: Mapping[str, Any]) -> str:
    model = task.get("model") or {}
    parts = []
    if model.get("displayName"):
        parts.append(str(model["displayName"]))
    if model.get("conf") is not None:
        parts.append(f"conf={model['conf']}")
    if model.get("sha256"):
        parts.append(f"sha256={str(model['sha256'])[:12]}…")
    return " · ".join(parts) or str(task.get("capability") or "—")


def _render_event_card(card: Mapping[str, Any] | None, side: str) -> str:
    if not card:
        return '<div class="ev empty">（该任务无更多事件）</div>'
    cage = card.get("cageNumber") or "（未识别）"
    det_lines = "".join(
        f"<li>{_esc(d['cameraId'])} · {_esc(d['label'])} · 置信度 {float(d['confidence']):.2f}</li>"
        for d in card.get("detections") or []
    ) or "<li>无检测框</li>"
    images = "".join(
        f"<figure><img src='{_esc(img['url'])}' alt='{_esc(img['cameraId'])}' loading='lazy'/>"
        f"<figcaption>{_esc(img['cameraId'])}</figcaption></figure>"
        for img in card.get("images") or []
    )
    return f"""
      <div class="ev">
        <div class="ev-head"><span class="side">{_esc(side)}</span>
          <strong>{_esc(card.get('time'))}</strong> · 笼号：{_esc(cage)}</div>
        <div class="ev-meta">触发：{_esc('、'.join(card.get('triggerCameras') or []) or '—')}　
          层：{_esc('、'.join(card.get('layers') or []) or '—')}</div>
        <ul>{det_lines}</ul>
        <div class="images">{images or '<span class="muted">无保存图片</span>'}</div>
      </div>"""


def render_html(payload: Mapping[str, Any]) -> str:
    task_a, task_b = payload["tasks"]
    generated_at = payload.get("generatedAt")

    meta_rows = [
        ("任务名称", _esc(task_a.get("taskName")), _esc(task_b.get("taskName"))),
        ("文件夹", _esc(task_a.get("folder")), _esc(task_b.get("folder"))),
        ("模型", _esc(_model_brief(task_a)), _esc(_model_brief(task_b))),
        ("capability", _esc(task_a.get("capability") or "—"), _esc(task_b.get("capability") or "—")),
        ("开始时间", _esc(task_a.get("startedAt") or "—"), _esc(task_b.get("startedAt") or "—")),
        ("结束时间", _esc(task_a.get("finishedAt") or "—"), _esc(task_b.get("finishedAt") or "—")),
    ]
    meta_html = "".join(
        f"<tr><th>{_esc(name)}</th><td>{a}</td><td>{b}</td></tr>" for name, a, b in meta_rows)

    metric_rows = [
        ("事件总数", task_a.get("events"), task_b.get("events"), 0),
        ("含笼号事件", task_a.get("eventsWithCage"), task_b.get("eventsWithCage"), 0),
        ("检测目标次数", task_a.get("detections"), task_b.get("detections"), 0),
        ("平均置信度", task_a.get("avgConfidence"), task_b.get("avgConfidence"), 3),
        ("最高置信度", task_a.get("maxConfidence"), task_b.get("maxConfidence"), 3),
        ("缺失图次数", task_a.get("missing"), task_b.get("missing"), 0),
        ("处理帧总数", task_a.get("totalProcessed"), task_b.get("totalProcessed"), 0),
        ("检出帧总数", task_a.get("totalDetected"), task_b.get("totalDetected"), 0),
    ]
    metric_html = "".join(
        f"<tr><th>{_esc(label)}</th><td>{_num(a, digits)}</td><td>{_num(b, digits)}</td>"
        f"<td>{_esc(_delta(a, b, digits))}</td></tr>"
        for label, a, b, digits in metric_rows)
    metric_html += "".join(
        f"<tr><th>类别 · {_esc(row['label'])}</th><td>{row['a']}</td><td>{row['b']}</td>"
        f"<td>{_esc(_delta(row['a'], row['b']))}</td></tr>"
        for row in payload.get("classes") or [])

    layer_html = "".join(
        f"<tr><td>{_esc(row['label'])}</td>"
        f"<td>{row['a']['events']}</td><td>{row['a']['detections']}</td>"
        f"<td>{_esc('、'.join(f'{k}×{v}' for k, v in row['a']['cameras'].items()) or '—')}</td>"
        f"<td>{row['b']['events']}</td><td>{row['b']['detections']}</td>"
        f"<td>{_esc('、'.join(f'{k}×{v}' for k, v in row['b']['cameras'].items()) or '—')}</td></tr>"
        for row in payload.get("layers") or [])

    def camera_table(task: Mapping[str, Any]) -> str:
        rows = "".join(
            f"<tr><td>{_esc(cam)}</td><td>{int(data.get('processed') or 0)}</td>"
            f"<td>{int(data.get('detected') or 0)}</td><td>{int(data.get('missing') or 0)}</td></tr>"
            for cam, data in sorted((task.get("cameraStats") or {}).items())
        )
        return (f"<table><thead><tr><th>相机</th><th>处理帧</th><th>检出帧</th><th>缺帧</th></tr></thead>"
                f"<tbody>{rows or '<tr><td colspan=\"4\">暂无数据</td></tr>'}</tbody></table>")

    cages = payload.get("cages") or {}
    cages_html = (
        f"<p><strong>两边都有：</strong>{_esc('、'.join(cages.get('both') or []) or '—')}</p>"
        f"<p><strong>仅任务A：</strong>{_esc('、'.join(cages.get('onlyA') or []) or '—')}　"
        f"<strong>仅任务B：</strong>{_esc('、'.join(cages.get('onlyB') or []) or '—')}</p>"
    )

    events_a = payload.get("events", {}).get("a") or []
    events_b = payload.get("events", {}).get("b") or []
    pairs = []
    for index in range(max(len(events_a), len(events_b))):
        card_a = events_a[index] if index < len(events_a) else None
        card_b = events_b[index] if index < len(events_b) else None
        pairs.append(
            f'<div class="pair">{_render_event_card(card_a, "A")}{_render_event_card(card_b, "B")}</div>')

    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"/>
<title>双模型巡检对比</title>
<style>
 body {{ font-family: -apple-system, "Microsoft YaHei", sans-serif; margin: 24px; color: #1f2937; }}
 h1 {{ font-size: 22px; }}
 h2 {{ font-size: 17px; margin-top: 26px; border-left: 4px solid #2563eb; padding-left: 8px; }}
 table {{ border-collapse: collapse; width: 100%; margin: 8px 0 16px; font-size: 13px; }}
 th, td {{ border: 1px solid #d1d5db; padding: 6px 8px; text-align: left; }}
 th {{ background: #f3f4f6; }}
 .muted {{ color: #6b7280; font-size: 12px; }}
 .pair {{ display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin: 12px 0; }}
 .ev {{ border: 1px solid #e5e7eb; border-radius: 8px; padding: 10px 12px; font-size: 13px; }}
 .ev.empty {{ color: #9ca3af; display: flex; align-items: center; justify-content: center; }}
 .ev-head {{ margin-bottom: 4px; }}
 .ev-meta {{ color: #6b7280; margin-bottom: 4px; }}
 .side {{ display: inline-block; background: #2563eb; color: #fff; border-radius: 4px;
          padding: 0 6px; margin-right: 4px; font-size: 12px; }}
 .images {{ display: flex; flex-wrap: wrap; gap: 8px; }}
 figure {{ margin: 0; width: 210px; }}
 figure img {{ width: 100%; border: 1px solid #d1d5db; border-radius: 4px; }}
 figcaption {{ font-size: 12px; color: #6b7280; margin-top: 2px; }}
 @media (max-width: 900px) {{ .pair {{ grid-template-columns: 1fr; }} }}
</style></head><body>
<h1>双模型巡检对比（方式 A）</h1>
<p class="muted">两次任务帧不同步，仅作统计与定性对照；生成时间：{_esc(generated_at)}</p>

<h2>任务信息</h2>
<table><thead><tr><th>项目</th><th>任务 A</th><th>任务 B</th></tr></thead>
<tbody>{meta_html}</tbody></table>

<h2>汇总对比</h2>
<table><thead><tr><th>指标</th><th>任务 A</th><th>任务 B</th><th>差值（B − A）</th></tr></thead>
<tbody>{metric_html}</tbody></table>

<h2>按层分布</h2>
<table><thead><tr><th>层</th><th>A 事件</th><th>A 检出次数</th><th>A 检出相机</th>
<th>B 事件</th><th>B 检出次数</th><th>B 检出相机</th></tr></thead>
<tbody>{layer_html}</tbody></table>

<h2>每路相机统计</h2>
<div class="pair">
  <div><strong>任务 A</strong>{camera_table(task_a)}</div>
  <div><strong>任务 B</strong>{camera_table(task_b)}</div>
</div>

<h2>笼号对比</h2>
{cages_html}

<h2>事件并排（按时间顺序，左 A 右 B）</h2>
{''.join(pairs) or '<p>两个任务都没有成组检测事件。</p>'}

<p class="muted" style="margin-top:28px">生成时间：{_esc(generated_at)}</p>
</body></html>
"""
