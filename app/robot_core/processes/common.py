from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
from typing import Awaitable, Callable

from app.robot_core.common.config import PlatformConfig, load_config


def parser(service: str) -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(prog=service)
    result.add_argument("--config")
    result.add_argument("--check", action="store_true", help="validate configuration and dependencies, then exit")
    return result


class _ControlSafeFormatter(logging.Formatter):
    """日志清洗：剔除 NUL 等控制字符（旧 traceback 里混入的 \\x00 会让 grep 把日志当二进制吞掉）。"""

    _CONTROL = {code: ord(" ") for code in range(32) if code not in (9, 10, 13)}

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        return text.translate(self._CONTROL).replace("\x00", " ")


def configure_logging(config: PlatformConfig, service: str) -> None:
    root = logging.getLogger()
    level = getattr(logging, str(config.values["runtime"]["log_level"]).upper())
    handler = logging.StreamHandler()
    handler.setFormatter(_ControlSafeFormatter(f"%(asctime)s %(levelname)s {service} %(message)s"))
    root.handlers = [handler]
    root.setLevel(level)


def check_output(service: str, config: PlatformConfig, extra: dict) -> None:
    print(json.dumps({"service": service, "status": "ok", "robotId": config.robot_id, **extra}, ensure_ascii=False))


def run(coroutine: Callable[[], Awaitable[None]]) -> None:
    async def supervise():
        loop = asyncio.get_running_loop()
        main_task = asyncio.current_task()
        signals = []
        for signum in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(signum, main_task.cancel)
                signals.append(signum)
            except NotImplementedError:  # Non-POSIX development environment.
                pass
        try:
            await coroutine()
        except asyncio.CancelledError:
            pass
        finally:
            for signum in signals:
                loop.remove_signal_handler(signum)

    try:
        asyncio.run(supervise())
    except KeyboardInterrupt:
        pass

