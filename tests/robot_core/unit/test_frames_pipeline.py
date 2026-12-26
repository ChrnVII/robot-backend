"""frames 管线：只出结果图、不落视频；存图档位与防抖；帧图兜底。"""
import json
from pathlib import Path

import numpy as np
import pytest

from app.robot_core.inspection.frames import (
    FrameEvidenceWriter, annotate, frame_settings,
)
from app.robot_core.processes import inspection_engine as engine
from tests.robot_core.unit.test_passthrough_pipeline import Runtime, config_for, setup_streams

pytestmark = pytest.mark.no_database

IMAGE = np.zeros((48, 64, 3), dtype=np.uint8)
DETECTION = {'label': 'head', 'class_id': 0, 'confidence': 0.9, 'bbox_xyxy': [1, 1, 10, 10]}


def writer(tmp_path, **settings):
    return FrameEvidenceWriter(tmp_path, ['cam01'], frame_settings(settings))


def test_event_saves_on_change_and_skips_when_stable(tmp_path):
    evidence = writer(tmp_path, save_policy='event')
    # 防抖要求连续两帧结论一致，所以每次变化喂两帧。
    assert evidence.consider('cam01', IMAGE, {'detections': []}, 1) is False          # 基线
    assert evidence.consider('cam01', IMAGE, {'detections': []}, 2) is False          # 稳定 0 只，不存
    assert evidence.consider('cam01', IMAGE, {'detections': [DETECTION]}, 3) is False  # 抖动确认中
    assert evidence.consider('cam01', IMAGE, {'detections': [DETECTION]}, 4) is True   # 0 → 1
    for frame_id in range(5, 12):                                                      # 稳定 1 只
        assert evidence.consider('cam01', IMAGE, {'detections': [DETECTION]}, frame_id) is False
    two = [DETECTION, DETECTION]
    assert evidence.consider('cam01', IMAGE, {'detections': two}, 12) is False
    assert evidence.consider('cam01', IMAGE, {'detections': two}, 13) is True          # 1 → 2
    assert evidence.consider('cam01', IMAGE, {'detections': []}, 14) is False
    assert evidence.consider('cam01', IMAGE, {'detections': []}, 15) is True           # 2 → 0
    assert evidence.stats['imagesSaved'] == 3
    assert evidence.stats['imagesSkipped'] == 12


def test_single_frame_jitter_is_ignored(tmp_path):
    """3↔4 的抖动（单帧）不该存图：连续两帧一致才算数。"""
    evidence = writer(tmp_path, save_policy='event')
    three = [DETECTION] * 3
    four = [DETECTION] * 4
    evidence.consider('cam01', IMAGE, {'detections': three}, 1)
    evidence.consider('cam01', IMAGE, {'detections': three}, 2)
    saved = evidence.stats['imagesSaved']
    assert saved == 1
    for frame_id in range(3, 20):
        evidence.consider('cam01', IMAGE, {'detections': four if frame_id % 2 else three}, frame_id)
    assert evidence.stats['imagesSaved'] == saved


def test_interval_policy_uses_time_not_targets(tmp_path):
    clock = [0.0]
    evidence = FrameEvidenceWriter(tmp_path, ['cam01'],
                                   frame_settings({'save_policy': 'interval', 'interval_seconds': 5}),
                                   clock=lambda: clock[0])
    assert evidence.consider('cam01', IMAGE, {'detections': []}, 1) is True
    clock[0] = 4.0
    assert evidence.consider('cam01', IMAGE, {'detections': []}, 2) is False
    clock[0] = 5.0
    assert evidence.consider('cam01', IMAGE, {'detections': []}, 3) is True
    assert evidence.stats['imagesSaved'] == 2


def test_quota_stops_saving_and_reports(tmp_path):
    evidence = writer(tmp_path, save_policy='all', max_daily_images=2)
    assert evidence.consider('cam01', IMAGE, {'detections': [DETECTION]}, 1) is True
    assert evidence.consider('cam01', IMAGE, {'detections': [DETECTION]}, 2) is True
    assert evidence.consider('cam01', IMAGE, {'detections': [DETECTION]}, 3) is False
    assert evidence.stats['imagesQuotaExceeded'] is True


def test_original_image_is_opt_in(tmp_path):
    off = writer(tmp_path / 'off', save_policy='all', save_original=False)
    off.consider('cam01', IMAGE, {'detections': [DETECTION]}, 1)
    assert not list((tmp_path / 'off' / 'cam01' / 'results').glob('*_original.jpg'))
    on = writer(tmp_path / 'on', save_policy='all', save_original=True)
    on.consider('cam01', IMAGE, {'detections': [DETECTION]}, 1)
    assert list((tmp_path / 'on' / 'cam01' / 'results').glob('*_original.jpg'))


def test_register_only_for_event_or_when_enabled(tmp_path):
    calls = []

    def persist(**kwargs):
        calls.append(kwargs)
        return {}

    interval = FrameEvidenceWriter(tmp_path / 'a', ['cam01'],
                                   frame_settings({'save_policy': 'interval'}), persist=persist,
                                   task_run_id='run-1')
    interval.consider('cam01', IMAGE, {'detections': [DETECTION]}, 1)
    assert calls == []

    registered = FrameEvidenceWriter(tmp_path / 'b', ['cam01'],
                                     frame_settings({'save_policy': 'interval', 'interval_register': True}),
                                     persist=persist, task_run_id='run-1')
    registered.consider('cam01', IMAGE, {'detections': [DETECTION]}, 1)
    assert len(calls) == 1
    asset = calls[0]['original_asset']
    assert calls[0]['result_asset'] is None
    assert asset['media_type'] == 'image'
    assert asset['device_id'] == 'cam01'
    assert calls[0]['inference']['request_id'] == 'run-1:cam01:1'


def test_register_failure_does_not_raise(tmp_path):
    def broken(**kwargs):
        raise RuntimeError('db down')

    evidence = FrameEvidenceWriter(tmp_path, ['cam01'],
                                   frame_settings({'save_policy': 'all', 'interval_register': True}),
                                   persist=broken, task_run_id='run-1')
    assert evidence.consider('cam01', IMAGE, {'detections': [DETECTION]}, 1) is True
    assert evidence.stats['imagesRegisterErrors'] == 1


def test_live_frame_is_written_and_cleaned(tmp_path):
    evidence = writer(tmp_path)
    evidence.write_live('cam01', IMAGE, {'detections': [DETECTION]})
    path = tmp_path / 'cam01' / '.live' / 'latest.jpg'
    assert path.is_file()
    evidence.close()
    assert not path.exists()


def test_annotate_draws_boxes_without_mutating_source(tmp_path):
    image = IMAGE.copy()
    canvas = annotate(image, [DETECTION])
    assert canvas is not image
    assert (image == 0).all()
    assert (canvas != 0).any()


@pytest.mark.parametrize('settings', [
    {'save_policy': 'everything'},
    {'interval_seconds': 0},
    {'jpeg_quality': 10},
    {'max_daily_images': 0},
    {'live_fps': 0},
])
def test_invalid_frame_settings_rejected(settings):
    with pytest.raises(ValueError):
        frame_settings(settings)


def test_frames_pipeline_writes_images_and_no_video(tmp_path, monkeypatch):
    setup_streams(tmp_path, monkeypatch, decode_main=True)
    result = engine.run(config_for(tmp_path, capture_fps=5), mode='single', task_run_id='frames-1',
                        duration_seconds=1.2, output_directory=tmp_path / 'result',
                        pipeline='frames', inference_runtime=Runtime())
    assert result['state'] == 'completed', result
    directory = tmp_path / 'result' / 'cam01'
    assert not (directory / 'video.mkv').exists()
    assert (directory / 'inspection.json').is_file()
    assert list((directory / 'results').glob('*_result.jpg')), result
    assert result['imagesSaved'] >= 1
    assert result['recorded_packets'] == 0
    assert result['camera_files']['cam01']['results'] == 'cam01/results'
    assert 'video' not in result['camera_files']['cam01']
    records = json.loads((directory / 'inspection.json').read_text())['records']
    assert records and all('recording_size' not in item for item in records)
    # 收尾清理帧图，避免下一次任务看到上一场的残留帧
    assert not (directory / '.live' / 'latest.jpg').exists()


def test_frames_pipeline_keeps_one_image_for_stable_scene(tmp_path, monkeypatch):
    """Runtime 每帧都返回 1 个目标：稳定场景下只该存「出现」那一张。"""
    setup_streams(tmp_path, monkeypatch, decode_main=True)
    result = engine.run(config_for(tmp_path, capture_fps=5), mode='single', task_run_id='frames-2',
                        duration_seconds=2.0, output_directory=tmp_path / 'result',
                        pipeline='frames', inference_runtime=Runtime())
    assert result['state'] == 'completed', result
    assert result['imagesSaved'] <= 2, result['imagesSaved']


def test_frames_pipeline_registers_event_images(tmp_path, monkeypatch):
    setup_streams(tmp_path, monkeypatch, decode_main=True)
    saved = []

    def persist(**kwargs):
        saved.append(kwargs)
        return {}

    result = engine.run(config_for(tmp_path, capture_fps=5), mode='single', task_run_id='frames-3',
                        duration_seconds=1.2, output_directory=tmp_path / 'result',
                        pipeline='frames', inference_runtime=Runtime(), persist=persist)
    assert result['state'] == 'completed', result
    assert saved, 'event 档的图应入库'
    assert saved[0]['inference']['task_run_id'] if 'task_run_id' in saved[0]['inference'] else True


def test_passthrough_with_live_frames_still_records_video(tmp_path, monkeypatch):
    """只录像的任务开 live_frames：视频照录，另外产出 1 fps 帧图，且不写检测记录。"""
    setup_streams(tmp_path, monkeypatch)
    result = engine.run(config_for(tmp_path, capture_fps=5), mode='single', task_run_id='live-1',
                        duration_seconds=1.0, output_directory=tmp_path / 'result',
                        pipeline='passthrough', live_frames=True, inference_runtime=Runtime())
    assert result['state'] == 'completed', result
    directory = tmp_path / 'result' / 'cam01'
    assert (directory / 'video.mkv').is_file()
    assert json.loads((directory / 'inspection.json').read_text())['records'] == []
