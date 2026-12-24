"""任务级清单 task.json：模型、保存策略、相机与起止时间。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from .paths import task_manifest_path


def write_task_manifest(directory: Path, payload: Mapping[str, Any]) -> None:
    path = task_manifest_path(directory)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.json.tmp')
    temporary.write_text(json.dumps(dict(payload), ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)


def update_task_manifest(directory: Path, **changes: Any) -> dict[str, Any]:
    path = task_manifest_path(directory)
    current: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                current = loaded
        except (OSError, ValueError):
            current = {}
    current.update(changes)
    write_task_manifest(directory, current)
    return current
