"""Fixed inspection storage layout; never accepts a client supplied path.

每个任务一个目录，任务下每个摄像头一个子目录::

    data/cams/<日期时间-任务名>/
        cam01/video.mkv          该路主码流原始转封装
        cam01/inspection.json    该路的检测记录
        cam02/...
"""

from datetime import datetime
from pathlib import Path
import re
from zoneinfo import ZoneInfo

_CAMERA_ID = re.compile(r'[A-Za-z0-9._-]{1,64}')


def data_root(config):
    return Path(__file__).resolve().parents[3] / "data"


def task_directory(config, task_name, run_id):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', task_name).strip(' .')[:80] or '巡检'
    stamp = datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y.%m.%d.%H%M%S.%f')
    prefix = f'{stamp}-'
    # ext4 文件名单项上限 255 字节：80 个汉字 + 时间戳会超限（NTFS 按字符计，本地测不出）
    while name and len((prefix + name).encode('utf-8')) > 200:
        name = name[:-1]
    return data_root(config) / 'cams' / f'{prefix}{name or "巡检"}'


def camera_directory(directory, camera_id):
    """任务目录下该路的子目录；camera_id 直接进路径，必须先校验。"""
    value = str(camera_id)
    if not _CAMERA_ID.fullmatch(value):
        raise ValueError(f'invalid camera id for storage path: {value!r}')
    return Path(directory) / value


def camera_video_path(directory, camera_id):
    return camera_directory(directory, camera_id) / 'video.mkv'


def camera_records_path(directory, camera_id):
    return camera_directory(directory, camera_id) / 'inspection.json'


def camera_journal_path(directory, camera_id):
    return camera_directory(directory, camera_id) / '.inspection.records'


def camera_results_dir(directory, camera_id):
    """检测结果图目录：frames 模式只往这里写 JPEG。"""
    return camera_directory(directory, camera_id) / 'results'


def live_frame_path(directory, camera_id):
    """帧墙用的最新一帧。同一个文件反复覆盖，不随任务时长增长。"""
    return camera_directory(directory, camera_id) / '.live' / 'latest.jpg'


def task_manifest_path(directory):
    """任务级清单：模型/保存策略/相机/起止时间，报告与任务列表先读它。"""
    return Path(directory) / 'task.json'


def events_directory(directory):
    """成组保存模型的事件目录：一次事件一个子目录。"""
    return Path(directory) / 'events'


def event_directory(directory, event_id):
    return events_directory(directory) / str(event_id)


def event_index_path(directory):
    return events_directory(directory) / 'index.json'


def report_directory(directory):
    return Path(directory) / 'report'
