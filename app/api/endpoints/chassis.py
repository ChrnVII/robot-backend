"""底盘 9101 控制台接口的白名单代理（浏览器 → 平台后端 → 127.0.0.1:9101）。

安全约定：
- 只允许下表 method + path 精确命中；其它路径（尤其 /api/vision/*）一律 404；
- 上游 JSON 与 HTTP 状态码原样透传（原底盘页面逻辑依赖 {ok:...} / HTTP 状态）；
- 连接失败 502、超时 504；上游不可达不会影响平台其它接口；
- 平台 JWT 鉴权由 router 统一挂载（与其它 /api/v1 路由一致）。
"""
from __future__ import annotations

import asyncio
import re

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from app.gateways.chassis import ChassisClient, ChassisTransportError

router = APIRouter(prefix="/chassis", tags=["chassis"])

_CATALOG_KINDS = {"routes", "tasks", "stations", "tracking"}

#: (method, path 正则, 超时秒)。顺序无关，逐条全匹配。
_ROUTES: list[tuple[str, re.Pattern[str], float]] = [
    ("GET", re.compile(r"^/api/(health|capabilities|status)$"), 1.5),
    ("GET", re.compile(r"^/api/rfid-locations$"), 1.5),
    ("POST", re.compile(r"^/api/rfid-locations$"), 3.0),
    ("GET", re.compile(r"^/api/manual/status$"), 1.5),
    ("POST", re.compile(r"^/api/manual/(start|heartbeat|stop)$"), 1.0),
    ("POST", re.compile(r"^/api/control$"), 2.0),
    ("GET", re.compile(r"^/api/full-house-mission$"), 3.0),
    ("POST", re.compile(r"^/api/full-house-mission$"), 9.0),
    ("GET", re.compile(r"^/api/timed-turn-test$"), 2.5),
    ("POST", re.compile(r"^/api/timed-turn-test$"), 9.0),
    ("GET", re.compile(r"^/api/catalog/(routes|tasks|stations|tracking)$"), 1.5),
    ("POST", re.compile(r"^/api/catalog/(routes|tasks|stations|tracking)$"), 3.0),
    ("POST", re.compile(r"^/api/(routes|tasks)/preview$"), 3.0),
]

_MAX_BODY_BYTES = 64 * 1024
_FORBIDDEN = re.compile(r"(vision|\.\.|\\|%2e%2e)", re.IGNORECASE)


def _not_allowed() -> JSONResponse:
    return JSONResponse(status_code=404, content={
        "ok": False, "error": "chassis_route_not_allowed",
        "message": "该底盘接口不在平台代理白名单内",
    })


def _upstream_path(raw: str) -> str:
    path = "/api/" + raw.strip("/")
    # 折叠重复斜杠，防止 /api//vision/... 之类绕过
    path = re.sub(r"/{2,}", "/", path)
    return path


def _match(method: str, upstream: str) -> float | None:
    for allowed_method, pattern, timeout in _ROUTES:
        if allowed_method == method and pattern.fullmatch(upstream):
            return timeout
    return None


def _client(request: Request) -> ChassisClient:
    base = getattr(getattr(request.app, "state", None), "chassis_base_url", None)
    return ChassisClient(base)


@router.api_route("/{path:path}", methods=["GET", "POST"])
async def proxy_chassis(path: str, request: Request) -> Response:
    raw = path or ""
    upstream = _upstream_path(raw)
    if _FORBIDDEN.search(raw) or _FORBIDDEN.search(upstream):
        return _not_allowed()
    timeout = _match(request.method, upstream)
    if timeout is None:
        return _not_allowed()
    body = await request.body() if request.method == "POST" else None
    if body is not None and len(body) > _MAX_BODY_BYTES:
        return JSONResponse(status_code=413, content={
            "ok": False, "error": "chassis_body_too_large", "message": "请求体过大",
        })
    query = request.scope.get("query_string", b"").decode("latin-1")
    try:
        status, payload, _ctype = await asyncio.to_thread(
            _client(request).request, request.method, upstream,
            query=query, body=body, timeout=timeout)
    except ChassisTransportError as error:
        return JSONResponse(status_code=error.status_code, content={
            "ok": False, "error": error.code, "message": str(error),
        })
    return Response(content=payload or b"{}", status_code=status, media_type="application/json")
