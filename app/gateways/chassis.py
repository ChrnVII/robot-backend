"""底盘 9101 服务客户端（仅本机回环 http://127.0.0.1:9101）。

两类用途：
- 平台后端：把白名单内的界面请求转发给 9101（浏览器不直连底盘、不暴露 /api/vision/*）；
- 拍照绑定：GET /api/timed-turn-test 读 tasks / cameraLocation.rowNo。

实现只用标准库 urllib（不新增依赖）；在 async 端点里通过 asyncio.to_thread 调用。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_BASE_URL = "http://127.0.0.1:9101"


def chassis_base_url() -> str:
    return str(os.environ.get("CHASSIS_API_URL") or DEFAULT_BASE_URL).rstrip("/")


class ChassisTransportError(RuntimeError):
    """连接失败/超时：status 区分 502(不可达) 与 504(超时)。"""

    def __init__(self, message: str, *, code: str = "chassis_unreachable", status_code: int = 502):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class ChassisClient:
    """极简 HTTP 客户端：GET/POST JSON，带超时；不跟随重定向。"""

    def __init__(self, base_url: str | None = None):
        self.base_url = (base_url or chassis_base_url()).rstrip("/")

    def request(self, method: str, path: str, *, query: str = "", body: bytes | None = None,
                timeout: float = 1.5) -> tuple[int, bytes, str]:
        """返回 (status, raw_body, content_type)；HTTP 4xx/5xx 也原样返回给调用方。"""
        url = f"{self.base_url}{path}" + (f"?{query}" if query else "")
        data = body if (body is not None and method != "GET") else None
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                payload = response.read(1_048_577)
                if len(payload) > 1_048_576:
                    raise ChassisTransportError("底盘响应过大", code="chassis_response_too_large", status_code=502)
                return response.status, payload, response.headers.get("Content-Type", "application/json")
        except urllib.error.HTTPError as error:
            try:
                payload = error.read(1_048_577)
            except Exception:  # noqa: BLE001
                payload = b""
            return error.code, payload, error.headers.get("Content-Type", "application/json") if error.headers else "application/json"
        except TimeoutError as error:
            raise ChassisTransportError(f"底盘服务超时（{timeout}s）", code="chassis_timeout", status_code=504) from error
        except urllib.error.URLError as error:
            reason = error.reason
            if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
                raise ChassisTransportError(f"底盘服务超时（{timeout}s）", code="chassis_timeout", status_code=504) from error
            raise ChassisTransportError(f"底盘服务不可达（{self.base_url}）：{reason}") from error
        except OSError as error:
            raise ChassisTransportError(f"底盘服务不可达（{self.base_url}）：{error}") from error

    # ------------------------- 识别后端用的两个只读/写辅助 ------------------------- #

    def timed_turn_test(self, timeout: float = 1.5) -> dict[str, Any]:
        status, payload, _ctype = self.request("GET", "/api/timed-turn-test", timeout=timeout)
        if status != 200:
            raise ChassisTransportError(f"底盘状态读取失败 HTTP {status}", status_code=502)
        value = json.loads(payload.decode("utf-8"))
        return value if isinstance(value, dict) else {}

    def read_row_sample(self, timeout: float = 0.8) -> dict[str, Any]:
        """读一次带底盘采样时间的鸡排状态；失败/无法对齐返回 unverified。"""
        requested = datetime.now(timezone.utc)
        try:
            body = self.timed_turn_test(timeout=timeout)
        except Exception as error:  # noqa: BLE001 - 拍照不能因底盘失败阻塞
            return {"status": "unverified", "rowNo": None, "reason": str(error)[:120],
                    "requestedAtUtc": requested.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                    "sampledAtUtc": None, "sampledOffsetMs": None}
        test = body.get("test") if isinstance(body, dict) else None
        test = test if isinstance(test, dict) else {}
        loc = test.get("cameraLocation") if isinstance(test.get("cameraLocation"), dict) else {}
        row = loc.get("rowNo")
        ok = (loc.get("kind") == "aisle" and isinstance(row, int) and not isinstance(row, bool) and row > 0)
        sampled_text = loc.get("sampledAtUtc")
        sampled_at = None
        if isinstance(sampled_text, str):
            try:
                sampled_at = datetime.fromisoformat(sampled_text.replace("Z", "+00:00"))
                if sampled_at.tzinfo is None:
                    sampled_at = None
                else:
                    sampled_at = sampled_at.astimezone(timezone.utc)
            except ValueError:
                sampled_at = None
        requested_text = requested.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        sampled_offset = (sampled_at - requested).total_seconds() * 1000.0 if sampled_at else None
        if sampled_at is None:
            ok = False
        return {
            "status": "ok" if ok else "unverified",
            "rowNo": row if ok else None,
            "reason": None if ok else ("invalid_sample_time" if sampled_at is None else "state_not_aisle"),
            "kind": loc.get("kind"),
            "fromCard": loc.get("fromCard"),
            "toCard": loc.get("toCard"),
            "missionId": test.get("missionId"),
            "missionStepNumber": test.get("missionStepNumber"),
            "requestedAtUtc": requested_text,
            "sampledAtUtc": sampled_at.isoformat(timespec="milliseconds").replace("+00:00", "Z") if sampled_at else None,
            "sampledOffsetMs": round(sampled_offset, 1) if sampled_offset is not None else None,
        }


def create_chassis_client() -> ChassisClient:
    return ChassisClient()
