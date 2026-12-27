"""Live cage passages. All timestamps are host-monotonic milliseconds."""
from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass, field
from threading import Lock
from typing import Any

from .cage_sync import CageReading, is_centered


@dataclass
class Sample:
    frame: Any
    pts: int
    timing: dict
    serial: int
    size: int = 0

    def image(self):
        return self.frame.to_ndarray(format="bgr24")


class History:
    """Bounded references to decoded frames, before the preview throttler."""

    def __init__(self, budget=40 * 1024**2):
        self.budget = budget
        self.skipped = 0
        self.frames = deque()
        self.size = 0
        self.epoch = 0
        self.last_source = None
        self.lock = Lock()
        self.serial = 0

    def add(self, frame, pts, timing):
        with self.lock:
            if self.frames:
                last = self.frames[-1]
                source = timing.get("src_pts")
                if (last.timing["detection_session"] != timing["detection_session"]
                        or (source is not None and self.last_source is not None and source < self.last_source)):
                    self.frames.clear()
                    self.size = 0
                    self.epoch += 1
                elif pts - last.pts < 45 or (source is not None and source == self.last_source):
                    return
            self.last_source = timing.get("src_pts")
            timing["source_epoch"] = self.epoch
            size = sum(p.buffer_size for p in getattr(frame, "planes", ()))
            if size > self.budget:
                self.skipped += 1
                return
            while self.frames and (len(self.frames) >= 20 or pts - self.frames[0].pts > 1200
                                   or self.size + size > self.budget):
                self.size -= self.frames.popleft().size
            self.serial += 1
            self.size += size
            self.frames.append(Sample(frame, pts, timing, self.serial, size))

    def recent(self, session, since):
        with self.lock:
            return [f for f in self.frames if f.pts >= since and f.timing["detection_session"] == session]


def pair_time(key, sample, calibration):
    return sample.pts - (calibration or {}).get(key, {}).get("delay_ms", 0)


def nearest_group(reference, sample, streams, skew, calibration=None):
    """Select nearest neighbours; enforce the span of the whole group per layer later."""
    group = {reference: sample}
    for camera, frames in streams.items():
        if camera == reference or not frames:
            continue
        def distance(frame):
            return abs(pair_time(camera, frame, calibration) - pair_time(reference, sample, calibration))
        match = min(frames, key=distance)
        if distance(match) <= skew:
            group[camera] = match
    return group


def layer_group(group, trigger, reference, cameras, skew, calibration=None):
    keep = {trigger: group[trigger]}
    for key in (reference, *cameras):
        if key not in group:
            continue
        times = [pair_time(k, f, calibration) for k, f in keep.items()] + [pair_time(key, group[key], calibration)]
        if max(times) - min(times) <= skew:
            keep[key] = group[key]
    return keep


@dataclass
class Passage:
    ident: int
    start: int
    last: int
    x: float
    velocity: float = 0.
    samples: deque = field(default_factory=lambda: deque(maxlen=24))
    best: list = field(default_factory=list)
    closed: bool = False
    ambiguous: bool = False
    verdict: dict | None = None

    def decision(self, band):
        votes = list(self.samples)[-3:]
        winner, count = Counter(r.number for _, r in votes).most_common(1)[0]
        support = [r for _, r in votes if r.number == winner and is_centered(r, band)]
        reason = None
        if self.ambiguous:
            reason = "track_ambiguous"
        elif any(r.weak_prefix and r.weak_prefix != str(winner) for _, r in self.samples):
            reason = "digit_conflict"
        elif any(r.clipped for _, r in votes):
            reason = "partial_plate"
        elif count < 2 or not support or sum(r.number == winner and r.margin >= .015 for _, r in votes) < 2:
            reason = "ocr_uncertain"
        elif any(len(str(r.number)) > len(str(winner)) and str(r.number).endswith(str(winner))
                 for _, r in self.samples):
            reason = "digit_conflict"
        elif any(r.number != winner and is_centered(r, band) and r.score >= max(s.score for s in support)
                 and not str(winner).endswith(str(r.number)) for _, r in self.samples):
            reason = "digit_conflict"
        return {
            "passageId": self.ident, "number": None if reason else winner,
            "suggestedCageNumber": winner if reason else None, "reviewReason": reason,
            "rawReadings": [{"pts": t, "number": r.number, "centerX": round(r.center_x, 4),
                             "weakPrefix": r.weak_prefix, "clipped": r.clipped,
                             "score": r.score, "margin": r.margin, "span": list(r.span_px)}
                            for t, r in self.samples],
        }


class PassageTracker:
    """Track horizontal movement independently of OCR labels and inference slots."""

    def __init__(self, profile):
        self.observe = profile["cageGate"]["centerRange"]
        self.band = profile["selectionCenterRange"]
        self.mid = sum(self.band) / 2
        self.period = (profile.get("cagePeriodSeconds") or 4.6) * 1000
        self.timeout = profile["referenceTimeoutMs"]
        self.gap = max(self.timeout, 1600 / profile["ocrFps"])
        self.tracks = []
        self.session = None
        self.sequence = 0
        self.limit = profile.get("maxPrimaryFrames", 2)
        self.deadline = profile.get("decisionTimeoutMs", self.period)
        self.orders = [sorted(v["columns"], key=v["columns"].get) for v in profile.get("calibration", {}).values()
                       if v.get("verified") and v.get("columns")]
        self.segment = 0
        self.direction = 0
        self.anchor = None
        self.last_seen = None
        self.last_ref = None
        self.status = {"centered": False}

    def _finish(self, track):
        track.closed = True
        if not track.best:
            return []
        reading = track.decision(self.band)
        pts = track.best[0][1]
        displacement = track.x - track.samples[0][1].center_x
        direction = (1 if displacement > 0 else -1) if abs(displacement) >= .08 else 0
        if direction and self.direction and direction != self.direction:
            self.segment += 1
            self.anchor = None
        self.direction = direction or self.direction
        reading.update(segmentId=self.segment, direction=direction, startMs=track.start, endMs=track.last)
        number = reading["number"]
        if number is not None and self.anchor:
            previous, when = self.anchor
            elapsed = (pts - when) / self.period
            adjacent = abs(int(number) - int(previous)) == 1
            if self.orders:
                # Route order is defined by the measured column, never YAML insertion order.
                adjacent = all(str(number) in order and str(previous) in order and
                               abs(order.index(str(number)) - order.index(str(previous))) == 1
                               for order in self.orders)
            if .5 <= elapsed <= 1.6 and not adjacent:
                reading.update(number=None, suggestedCageNumber=number, reviewReason="sequence_conflict")
        if self.orders and number is not None and not all(str(number) in order for order in self.orders):
            reading.update(number=None, suggestedCageNumber=number, reviewReason="position_conflict")
        if reading["number"] is not None and all(r.number != reading["number"] for _, _, r, _ in track.best):
            reading.update(number=None, suggestedCageNumber=number, reviewReason="missing_support")
        if reading["number"] is not None:
            self.anchor = number, pts
        track.verdict = reading
        groups = []
        for _, _, r, group in track.best:
            # An incorrect OCR image must not be offered as proof of a corrected number.
            if reading["number"] is not None and r.number != reading["number"]:
                continue
            groups.append((dict(reading, centerX=round(r.center_x, 4), score=r.score,
                                referenceSpan=list(r.span_px)), group))
            if len(groups) == self.limit:
                break
        track.best.clear()
        if self.status.get("passageId") == track.ident:
            self.status.update(reading)
        return groups

    def expire(self, now, session, final=False):
        reset = session != self.session or final
        expired = self.last_ref is not None and now - self.last_ref > self.timeout
        jobs = []
        for track in self.tracks[:]:
            gone = reset or expired or now - track.last > self.gap
            if not track.closed and (gone or (track.best and now - track.best[0][1] >= self.deadline)):
                jobs.extend(self._finish(track))
            if gone:
                self.tracks.remove(track)
        if reset or expired:
            self.segment += 1
            self.direction = 0
            self.anchor = self.last_seen = self.last_ref = None
            self.session = session
            self.status = {"centered": False, "reviewReason": "stale_reference"}
        return jobs

    def feed(self, pts, session, reading: CageReading | None, group):
        jobs = self.expire(pts, session)
        self.last_ref = pts
        readings = [] if reading is None else [reading, *reading.alternatives]
        visible = [r for r in readings if is_centered(r, self.observe)]
        self.status = {"centered": False}
        matched = set()
        crowded = sum(is_centered(r, self.band) for r in visible) > 1
        for r in visible:
            self.last_seen = pts
            choices = []
            for track in self.tracks:
                dt = pts - track.last
                if dt <= 0 or track.ident in matched:
                    continue
                dx = abs(track.x + track.velocity * dt - r.center_x)
                if dx <= min(.32, .085 + dt * 1.6 / self.period):
                    choices.append((dx, track.ident, track))
            choices.sort()
            if choices and choices[0][2].closed:
                last = choices[0][2]
                # A return from outside the gate starts another physical pass.
                if (last.x < self.band[0] - .03 or last.x > self.band[1] + .03) and is_centered(r, self.band):
                    self.tracks.remove(last)
                    self.segment += 1
                    self.anchor = None
                    choices = []
            if choices:
                track = choices[0][2]
                if len(choices) > 1 and choices[1][0] - choices[0][0] < .04:
                    track.ambiguous = choices[1][2].ambiguous = True
                track.velocity = (r.center_x - track.x) / (pts - track.last)
                track.x, track.last = r.center_x, pts
            else:
                self.sequence += 1
                track = Passage(self.sequence, pts, pts, r.center_x)
                self.tracks.append(track)
            matched.add(track.ident)
            if not track.closed:
                track.samples.append((pts, r))
                track.ambiguous |= crowded
            if is_centered(r, self.band):
                if not track.closed:
                    track.best.append((abs(r.center_x - self.mid), pts, r, group))
                    track.best.sort(key=lambda item: (item[0], -item[2].score))
                    del track.best[2:]
                if not self.status["centered"]:
                    self.status = dict(track.verdict or track.decision(self.band), centered=True,
                                       centerX=round(r.center_x, 4), score=r.score)
                if not track.closed and len(track.best) == 2 and len(track.samples) >= 3:
                    a, b = [v[2].center_x - self.mid for v in track.best]
                    if a * b <= 0 and not crowded and track.decision(self.band)["number"] is not None:
                        jobs.extend(self._finish(track))
            elif track.best and not track.closed:
                jobs.extend(self._finish(track))
        return jobs


def filter_targets(raw, image, allowed, band, threshold, rejected):
    height, width = image.shape[:2]
    kept = []
    for det in raw or ():
        if not isinstance(det, dict) or (allowed and det.get("label") not in allowed):
            rejected["class"] += 1
            continue
        try:
            x0, y0, x1, y1 = map(float, det.get("bbox_xyxy") or ())
            confidence = float(det["confidence"])
        except (KeyError, TypeError, ValueError, OverflowError):
            rejected["invalid"] += 1
            continue
        center = (x0+x1) / (2*width)
        if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height):
            rejected["invalid"] += 1
        elif not threshold < confidence <= 1:
            rejected["confidence"] += 1
        elif not is_centered(center, band):
            rejected["position"] += 1
        else:
            kept.append(dict(det, center_x=round(center, 4)))
    return kept
