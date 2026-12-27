"""Read-only OCR replay. Input order is video time, not wall-clock inference time."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import av
import yaml

from app.common.models import model_profile
from .cage_sync import recognize_number
from .cage_tracking import PassageTracker


def replay(video, profile, *, duration=None):
    tracker = PassageTracker(profile)
    gate = profile["cageGate"]
    start = None
    last = -1
    session = 1
    with av.open(str(video)) as source:
        for frame in source.decode(video=0):
            if frame.pts is None:
                continue
            now = round(frame.pts * frame.time_base * 1000)
            if start is None:
                start = now
            stamp = now - start
            if duration and stamp > duration * 1000:
                break
            if last >= 0 and stamp < last:
                session += 1
                last = -1
            if last >= 0 and stamp - last < 1000 / profile["ocrFps"] - 1:
                continue
            last = stamp
            reading = recognize_number(frame.to_ndarray(format="bgr24"), min_score=gate["minScore"],
                                       roi=gate.get("roi"), preserve_zeros=bool(profile.get("calibration")))
            yield {"type": "sample", "ms": stamp, "session": session,
                   "numbers": [r.number for r in (reading, *reading.alternatives)] if reading else []}
            for verdict, selected in tracker.feed(stamp, session, reading, stamp):
                yield dict(verdict, type="selection", selectedMs=selected)
    if start is None:
        raise ValueError("视频无带时间戳的画面")
    for verdict, selected in tracker.expire(last, session, final=True):
        yield dict(verdict, type="selection", selectedMs=selected)


def main():
    parser = argparse.ArgumentParser(description="离线重放编号相机，不写入巡检任务")
    parser.add_argument("video", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--config", type=Path, default=Path("configs/hardware.yaml"))
    parser.add_argument("--duration", type=float)
    args = parser.parse_args()
    model = yaml.safe_load(args.config.read_text(encoding="utf8"))["models"]["dead_chicken_bottom"]
    profile = model_profile(model)
    with args.output.open("x", encoding="utf8") as report:
        for row in replay(args.video, profile, duration=args.duration):
            report.write(json.dumps(row, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
