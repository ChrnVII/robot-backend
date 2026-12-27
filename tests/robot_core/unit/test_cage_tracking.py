"""Offline regression cases for cage identity, timing and live evidence."""
import json
import time
from collections import Counter
from copy import deepcopy
from types import SimpleNamespace

import av
import pytest
from app.common.models import model_profile
from app.robot_core.inspection.cage_tracking import History, PassageTracker, Sample, filter_targets, layer_group, nearest_group
from app.robot_core.inspection.cage_evidence import recover_registrations
from app.robot_core.processes import inspection_engine as engine
from tests.robot_core.unit.test_cage_pipeline import CAGE_PROFILE
from tests.robot_core.unit.test_passthrough_pipeline import config_for
import numpy as np
import cv2
from app.robot_core.inspection.cage_sync import _templates, recognize_number, CageReading

def plate(code, x=.5, faded=False):
    labels, aspects, bank = _templates()
    image = np.full((720, 1280, 3), 100, np.uint8)
    masks = []
    for digit in code:
        k = np.where(labels == int(digit))[0][0]
        w = round(aspects[k]*82)
        masks.append(cv2.resize((bank[k].reshape(24,20)>0).astype(np.uint8), (w,82), interpolation=cv2.INTER_NEAREST))
    left = round(x*1280 - (sum(m.shape[1] for m in masks) + 18*(len(masks)-1))/2)
    for i, mask in enumerate(masks):
        image[30:112,left:left+mask.shape[1],2] += mask * (9 if faded and not i else 85)
        left += mask.shape[1]+18
    return image


pytestmark = pytest.mark.no_database


def profile():
    settings = deepcopy(CAGE_PROFILE['dead_chicken_bottom'])
    settings['profile'].update(ocr_fps=5, reference_timeout_ms=600, fallback_fps=1)
    return settings


@pytest.mark.parametrize('reverse', [False, True])
def test_wide_observation_does_not_spend_center_frames(reverse):
    tracker = PassageTracker(model_profile(profile()))
    jobs = []
    for i, x in enumerate([.27, .35, .46, .57]):
        r = recognize_number(plate('128', 1-x if reverse else x))
        assert r.number == 128
        jobs += tracker.feed(200*i, 1, r, i)
    jobs += tracker.expire(900, 1, True)
    assert sorted(index for _, index in jobs) == [2, 3]
    assert {reading['number'] for reading, _ in jobs} == {128}


@pytest.mark.parametrize(('codes', 'expected'), [
    (['128', '28', '128'], 128), (['128', '28', '28'], None),
    (['128', None, '128'], 128), (['13', '73', '14'], None),
    (['11', '17', '12'], None), (['28', '28', '28'], 28), (['28'], None)
])
def test_votes(codes, expected):
    tracker = PassageTracker(model_profile(profile()))
    jobs = []
    for i, code in enumerate(codes):
        jobs += tracker.feed(i * 200, 1, recognize_number(plate(code)) if code else None, i)
    jobs += tracker.expire(850, 1, True)
    assert 1 <= len(jobs) <= 2
    assert {reading['number'] for reading, _ in jobs} == {expected}
    assert {reading['passageId'] for reading, _ in jobs} == {1}


def test_stop_and_reconnect():
    tracker = PassageTracker(model_profile(profile()))
    r = CageReading(28, .5, .95, (430, 710))
    jobs = []
    for i in range(40):
        jobs += tracker.feed(i * 200, 1, r, i)
    assert len(jobs) == 2
    assert not tracker.expire(12600, 1)
    assert not tracker.status['centered']
    assert not tracker.feed(12800, 2, r, 40)
    [(decision, group)] = tracker.expire(13000, 2, True)
    assert group == 40 and decision['number'] is None


def test_distinct_source_frames_only():
    history = History()
    for t, src in [(0, 500), (100, 500), (200, 510), (300, 1)]:
        history.add(None, t, {'src_pts': src, 'detection_session': 1})
    assert history.serial == 3 and history.epoch == 1
    assert [s.pts for s in history.recent(1, 0)] == [300]
    assert not history.recent(2, 0)


@pytest.mark.parametrize('dt', [199, 200, 201])
def test_maximum_span(dt):
    def sample(t):
        return Sample(None, t, {}, 1)
    group = nearest_group('cam05', sample(1000), {'cam01': [sample(1000-dt)], 'cam02': [sample(1180)]}, 200)
    if dt > 200:
        assert 'cam01' not in group
    else:
        selected = layer_group(group, 'cam01', 'cam05', ['cam02'], 200)
        assert set(selected) == {'cam01', 'cam05'}


def test_rejects_bad_detections():
    rejected = Counter()
    good = dict(label='dead-bottom', confidence=.75, bbox_xyxy=[490, 200, 700, 340])
    rows = [good, dict(good, confidence=.7), dict(good, label='other'),
            dict(good, bbox_xyxy=[1, 1, 5, 20]), dict(good, bbox_xyxy=[500, 200, 200, 300])]
    assert len(filter_targets(rows, plate('128'), {'dead-bottom'}, (.38,.62), .7, rejected)) == 1
    assert rejected == {'confidence': 1, 'class': 1, 'invalid': 1, 'position': 1}


@pytest.mark.parametrize('outage', [False, True])
def test_eight_streams_and_storage_replay(tmp_path, monkeypatch, outage):
    model = profile()
    model['profile']['detect_cameras'].append('cam07')
    model['profile']['group_rules']['cam07'] = ['cam05', 'cam07', 'cam08']
    config = config_for(tmp_path, count=8, inference_batch_size=2)
    config.values['models'] = {'dead_chicken_bottom': model}
    image = plate('128')
    class Reader(engine.RtspStreamReader):
        def run(self):
            self.sessions = 1
            self.keyframes_rx = 1
            if outage and '.15:' in self.url:
                self._stop_event.wait(5)
                return
            frame = av.VideoFrame.from_ndarray(image, format='bgr24')
            while not self._stop_event.is_set():
                self.decoded_frames += 1
                self.last_frame_at = time.monotonic()
                now = self.timeline.now_ms()
                self.slot.put(frame, now, now)
                self._stop_event.wait(.06)

    class Runtime:
        def predict_batch(self, requests):
            assert len(requests) <= 2
            return [SimpleNamespace(
                request_id=req.request_id, status="ok", model_id="dead", model_version="1",
                model_sha256="abc", latency_ms=1, result={"detections": [
                    dict(label='dead-bottom', confidence=.95, bbox_xyxy=[520, 300, 700, 500])]})
                    for req in reversed(requests)]

    def unavailable(**kwargs):
        raise RuntimeError("offline")

    monkeypatch.setattr(engine, 'RtspStreamReader', Reader)
    root = tmp_path / 'task'
    result = engine.run(config, mode="eight", capability='dead_chicken_bottom', task_run_id="test",
                        pipeline="frames", output_directory=root, duration_seconds=1.25,
                        inference_runtime=Runtime(), persist=unavailable)
    assert result['state'] == 'completed', result
    events = [json.loads(p.read_text(encoding='utf8')) for p in root.glob('events/*/event.json')]
    assert {e['layer'] for e in events} == ({'L1','L2','L4'} if outage else {'L1','L2','L3','L4'})
    assert all(e['cageNumber'] == (None if outage else 128) and e['skewMs'] <= 200 for e in events)
    if not outage:
        assert result['processed'] == 8
        layer = next(e for e in events if e['layer'] == 'L3')
        assert layer['cageImage'] != layer['images']['cam05']
    saved = []
    assert recover_registrations(tmp_path, lambda **row: saved.append(row)) == len(events)
    assert recover_registrations(tmp_path, lambda **row: saved.append(row)) == 0
    assert all('.tmp-' not in row['original_asset']['uri'] for row in saved)
    assert len({row['inference']['request_id'] for row in saved}) == len(events)


def test_adjusted_times_and_config_guard():
    settings = profile()
    raw = settings["profile"]
    raw["calibration"] = {"cam01": {"delay_ms": 120}}
    with pytest.raises(ValueError):
        model_profile(settings)
    raw["calibration_id"] = "test"
    params = model_profile(settings)
    ref = Sample(None, 1000, {}, 1)
    candidates = [Sample(None, 1000, {}, 1), Sample(None, 1120, {}, 2)]
    group = nearest_group("cam05", ref, {"cam01": candidates}, 100, params["calibration"])
    assert group["cam01"].serial == 2
    raw["max_primary_frames"] = 3
    with pytest.raises(ValueError):
        model_profile(settings)


def test_valid_route_order_and_missing_digit():
    params = model_profile(profile())
    params.update(calibration={"cam01": {"verified": True, "columns": {"127": 1, "128": 2, "130": 3}}})
    tracker = PassageTracker(params)
    jobs = []
    for n, t in [(127, 0), (28, 4600), (130, 9200)]:
        for ms in range(t, t+600, 200):
            jobs += tracker.feed(ms, 1, CageReading(n, .5, .9, (300, 450)), ms)
        jobs += tracker.expire(t+1200, 1)
    assert [r["number"] for r, _ in jobs] == [127, 127, None, None, 130, 130]
    assert jobs[2][0]["reviewReason"] == "position_conflict"


def test_single_submission_and_two_signs():
    tracker = PassageTracker(dict(model_profile(profile()), maxPrimaryFrames=1))
    jobs = []
    for ms in range(0, 1000, 200):
        other = CageReading(29, .58, .96, (700, 760))
        jobs += tracker.feed(ms, 1, CageReading(28, .42, .94, (480, 550), alternatives=(other,)), ms)
    jobs += tracker.expire(1100, 1, True)
    assert len(jobs) == 2
    assert all(r["number"] is None and r["reviewReason"] == "track_ambiguous" for r, _ in jobs)


def test_replay_real_decoder(tmp_path):
    from app.robot_core.inspection.cage_replay import replay
    path = tmp_path / "sample.mkv"
    with av.open(str(path), "w") as output:
        stream = output.add_stream("ffv1", rate=5)
        stream.width, stream.height, stream.pix_fmt = 1280, 720, "bgr0"
        for x in [.27, .35, .46, .57]:
            frame = av.VideoFrame.from_ndarray(plate("128", x), format="bgr24")
            for packet in stream.encode(frame):
                output.mux(packet)
        for packet in stream.encode():
            output.mux(packet)
    result = list(replay(path, model_profile(profile())))
    assert [item["selectedMs"] for item in result if item["type"] == "selection"] == [400, 600]


def test_cage_start_guards(tmp_path):
    from app.robot_core.inspection.selection import detection_cameras
    params = model_profile(profile())
    for pipeline, cameras in [("inference", ["cam05"]), ("frames", ["cam01"])]:
        with pytest.raises(ValueError):
            detection_cameras(params, pipeline, cameras)
    params["detectCameras"] = ["cam01"]
    with pytest.raises(ValueError):
        detection_cameras(params, "frames", ["cam05"])


@pytest.mark.parametrize("strategy", ["review", "shadow"])
def test_review_policy(tmp_path, monkeypatch, strategy):
    from tests.robot_core.unit.test_cage_pipeline import CenteredRuntime
    from tests.robot_core.unit.test_passthrough_pipeline import setup_streams
    setup_streams(tmp_path, monkeypatch, decode_main=True)
    monkeypatch.setattr(engine, "recognize_cage_number", lambda *a, **kw: CageReading(128, .5, .94, (20, 42)))
    config = config_for(tmp_path, count=6)
    model = profile()
    model["profile"].update(strategy=strategy, max_primary_frames=1)
    config.values["models"] = {"dead_chicken_bottom": model}
    root = tmp_path / "result"
    runtime = CenteredRuntime()
    result = engine.run(config, mode="custom", camera_ids=["cam05", "cam06"], capability="dead_chicken_bottom",
                        task_run_id="test", duration_seconds=.95, pipeline="frames",
                        output_directory=root, inference_runtime=runtime)
    assert result["state"] == "completed"
    assert runtime.calls == 1
    assert (root / "passages.jsonl").is_file()
    events = [json.loads(p.read_text(encoding="utf8")) for p in root.glob("events/*/event.json")]
    if strategy == "shadow":
        assert not events
    else:
        assert len(events) == 1
        assert events[0]["cageNumber"] is None
        assert events[0]["suggestedCageNumber"] == 128


def test_faded_prefix_veto_without_false_repair():
    tracker = PassageTracker(model_profile(profile()))
    jobs = []
    for i in range(3):
        reading = recognize_number(plate("128", faded=True))
        assert reading.number == 28
        assert reading.weak_prefix == "128"
        jobs += tracker.feed(i * 200, 1, reading, i)
    jobs += tracker.expire(700, 1, final=True)
    assert len(jobs) == 2
    assert all(row["number"] is None and row["reviewReason"] == "digit_conflict" for row, _ in jobs)
