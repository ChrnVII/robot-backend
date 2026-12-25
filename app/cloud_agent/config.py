"""cloud-agent 配置：TOML 文件 + 环境变量 + 命令行，外加运行期落盘。

优先级：命令行参数 > 环境变量 > TOML 文件 > 默认值。

与 monitor 的 agent 相比，这里多了三件事：

1. **配置可写回**。页面改地址、共享目录、并发数时，由本进程独占写入 TOML，
   backend 不碰文件——避免两个进程同时改同一份配置。
2. **凭据不进 TOML**。token 仍然只存在 `credentials.py` 管理的槽里（0600），
   配置文件里只有非敏感项，可以放心被页面读取。
3. **地址推导要显式**：`server` 只负责 HTTP 根，`ws_base` 负责 WS 根，留空时
   就等于 `http_base`（最后拼 WS 地址时才把 http(s) 映射成 ws(s)）。不再从 URL 里
   "切掉 WS 路径"来反推 base——新端点路径更长，且 HTTP 与 WS 可能不在同一个前缀下，
   猜错只会表现为"能连上但一直 404"，极难排查。
"""

from __future__ import annotations

import json
import os
import ssl
import tomllib
from dataclasses import dataclass, fields, replace
from pathlib import Path
from urllib.parse import urlsplit

ENV_PREFIX = "ROBOT_CLOUD_AGENT_"

# --- 平台端点 -----------------------------------------------------------
# 相对 `http_base` / `ws_base` 的路径集中在这里：同一个路径在 enroll、uploader、
# events、client 里各写一遍，换地址时必然漏改一处。
HEALTH_PATH = "/api/inspection-robot/health"
ENROLL_PATH = "/internal/inspection-robot/enroll"
ENROLL_STATUS_PATH = "/internal/inspection-robot/enroll/{pending_id}"
UPLOAD_STATUS_PATH = "/internal/inspection-robot/uploads/{upload_id}/status"
UPLOAD_CHUNK_PATH = "/internal/inspection-robot/uploads/{upload_id}/chunks/{index}"
UPLOAD_COMPLETE_PATH = "/internal/inspection-robot/uploads/{upload_id}/complete"
EVENTS_PATH = "/internal/inspection-robot/events"
SNAPSHOT_PATH = "/internal/inspection-robot/snapshot/{command_id}"
SYNC_REQUEST_PATH = "/internal/inspection-robot/sync-requests"
# WS 路径由平台固定，可配的是它前面的根（ws_base）。
WS_PATH = "/ws/inspection-robot/agent"
MEDIA_PATH = "/media"

# 只允许写回这些字段：token / agent_id / instance_id 属于凭据，绝不能落进 TOML。
PERSISTED_FIELDS = (
    "server",
    "ws_base",
    "tenant_code",
    "root",
    "name",
    "heartbeat_interval",
    "max_concurrent_uploads",
    "verify_tls",
    "log_dir",
    "log_level",
    "state_dir",
    "control_socket",
    "backend_url",
)


# --- 地址小工具 ---------------------------------------------------------


class ConfigError(Exception):
    pass


_WS_SCHEMES = {"http": "ws", "https": "wss", "ws": "ws", "wss": "wss"}


def http_base_of(server: str) -> str:
    """由 server 推出的 HTTP 根：统一成 http(s)、去尾斜杠、保留路径前缀。

    非法/空地址返回 ""，让调用方决定是"还没有地址"还是"地址写错了"。
    """
    text = (server or "").strip()
    if not text:
        return ""
    parts = urlsplit(text)
    scheme = {"ws": "http", "wss": "https"}.get(parts.scheme, parts.scheme)
    if scheme not in ("http", "https") or not parts.netloc:
        return ""
    return f"{scheme}://{parts.netloc}{parts.path.rstrip('/')}"


def normalize_ws_base(value: str) -> str:
    """显式写的 ws_base 只做去尾斜杠；协议在拼 WS 地址时才映射，允许写 http(s)。"""
    return (value or "").strip().rstrip("/")


def ws_ssl(url: str, verify_tls: bool) -> bool | ssl.SSLContext | None:
    """websockets 的 `ssl` 参数。

    三点需要注意：

    1. `ws://` 不能带 ssl（websockets 会直接报错），所以返回 None；
    2. wss 且要校验时给 True，让 websockets 用系统默认上下文；
    3. 不校验时必须自己造一个 `check_hostname=False` 的上下文——传 False 的含义是
       "整条连接不走 TLS"，握手会失败，而不是"跳过证书校验"。
    """
    if not (url or "").strip().lower().startswith("wss://"):
        return None
    if verify_tls:
        return True
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def ws_url_of(ws_base: str) -> str:
    """把 WS 根拼成控制通道地址：协议在最后一步才映射成 ws/wss。"""
    base = (ws_base or "").strip().rstrip("/")
    if not base:
        raise ConfigError("缺少云端地址：server 与 ws_base 至少要填一个")
    scheme, _, rest = base.partition("://")
    mapped = _WS_SCHEMES.get(scheme)
    if mapped is None or not rest:
        raise ConfigError(f"ws_base 的协议不对：{scheme!r}，应为 http/https/ws/wss")
    return f"{mapped}://{rest}{WS_PATH}"


@dataclass
class AgentConfig:
    # HTTP 根地址：`https://域名` 或带路径前缀的 `https://域名/robot`。
    server: str = ""
    # WS 根地址。留空表示等于 http_base（拼 WS 地址时才把 http(s) 换成 ws(s)）；
    # 平台把 /ws/ 与 /internal/ 放在不同前缀时在这里显式写，例如 wss://域名/ws。
    ws_base: str = ""
    # 企业编号（平台租户编码）。注册与轮换都要带，平台靠它把机器人归到某个企业。
    tenant_code: str = ""
    # 仅用于命令行 / 环境变量覆盖；不写回文件，也不在页面展示
    token: str = ""
    # 共享目录：任意绝对路径。为空表示还没配置，进程会停在"未注册/未配置"状态。
    root: str = ""
    name: str | None = None
    heartbeat_interval: float = 15.0
    max_concurrent_uploads: int = 3
    verify_tls: bool = True
    # 凭据目录；生产由环境变量指到 /var/lib/robot/cloud-agent
    state_dir: str | None = None
    # 注册后由云端分配，轮换 token 时要带上
    agent_id: str | None = None
    # 云端的身份，与地址无关。换地址时靠它认出"还是那一台"。
    instance_id: str | None = None
    log_dir: str | None = None
    log_level: str = "INFO"
    open_timeout: float = 10.0
    http_timeout: float = 60.0
    # 本地控制面（UDS）。相对路径按进程工作目录解析。
    control_socket: str = "run/cloud-agent.sock"
    # 本地 backend 的 HTTP 地址。媒体上行要连它的 /ws/camera/preview，
    # 云台/预置点/快照要打它的设备接口——这几件事都发生在 backend 进程里，
    # 不能在本进程内直接调函数。
    #
    # 默认 8100：这是 robot backend 的约定端口（见 readme 与 deploy/quick_start_up.sh
    # 的 BACKEND_PORT）。**不要用 8000** —— 那是平台后端/本机开发服务的常用端口，
    # 指过去会把预设点/快照/预览全部打到云端，表现为"相机不可用"或
    # "本机预览通道不可用：did not receive a valid HTTP response"。
    backend_url: str = "http://127.0.0.1:8100"
    # 给 backend 的令牌。留空时自动签发（同一份 ROBOT_JWT_SECRET）；
    # 只有 backend 与 agent 用了不同 secret 时才需要手填。
    backend_token: str = ""
    # 本次启动读到的配置文件路径；页面保存时写回同一个文件。
    config_path: str | None = None

    def __post_init__(self) -> None:
        # 记下"有没有显式配 ws_base"：没配时它要一直跟着 server 走，
        # 配了之后就不能因为换 server 被悄悄改掉。
        object.__setattr__(self, "_ws_base_configured", bool(str(self.ws_base).strip()))
        self.ws_base = normalize_ws_base(self.ws_base) or http_base_of(self.server)

    def __setattr__(self, name: str, value: object) -> None:
        # 直接改 server 的场景（凭据回填、页面切凭据）不经过 replace()，
        # 这里把推导出来的 ws_base 同步过去，避免 WS 还连在旧域名上。
        object.__setattr__(self, name, value)
        if name == "server" and not getattr(self, "_ws_base_configured", False):
            object.__setattr__(self, "ws_base", http_base_of(str(value or "")))

    def validate(self) -> None:
        """只校验"给了的值是否合法"。

        server / root / token 是否齐全不在这里判断：它们可以从凭据文件补，
        由运行期的 supervisor 统一解析并给出更准确的报错。
        """
        if self.max_concurrent_uploads < 1:
            raise ConfigError("max_concurrent_uploads 至少为 1")
        if self.heartbeat_interval <= 0:
            raise ConfigError("heartbeat_interval 必须大于 0")
        if self.control_socket.strip() == "":
            raise ConfigError("control_socket 不能为空")
        if not self.backend_url.strip().startswith(("http://", "https://")):
            raise ConfigError(f"backend_url 必须是 http(s) 地址：{self.backend_url!r}")
        if self.server.strip():
            _ = self.http_base  # 协议写错要在这里就炸，而不是等到连的时候
        if self.ws_base.strip():
            scheme = urlsplit(self.ws_base).scheme
            # 显式值允许 http(s)（与 server 同形），拼 WS 地址时才映射成 ws(s)
            if scheme not in ("http", "https", "ws", "wss"):
                raise ConfigError(
                    f"ws_base 的协议不对：{scheme!r}，应为 http/https/ws/wss"
                )

    # --- 派生 URL -------------------------------------------------------

    @property
    def _parts(self):
        return urlsplit(self.server.strip())

    @property
    def ws_url(self) -> str:
        """控制通道的完整地址（协议在最后一步映射成 ws/wss）。"""
        return ws_url_of(self.ws_base)

    @property
    def media_ws_url(self) -> str:
        """媒体上行的完整地址（与控制通道同前缀，多一个 /media）。"""
        return f"{self.ws_url}{MEDIA_PATH}"

    @property
    def http_base(self) -> str:
        parts = self._parts
        scheme = {"ws": "http", "wss": "https"}.get(parts.scheme, parts.scheme)
        if scheme not in ("http", "https") or not parts.netloc:
            raise ConfigError(f"server 的协议不对：{parts.scheme!r}，应为 http/https/ws/wss")
        return f"{scheme}://{parts.netloc}{self._base_path()}"

    def _base_path(self) -> str:
        # 路径前缀原样保留，不再尝试从 URL 里切掉 WS 路径：新路径更长，
        # 且 HTTP 与 WS 的前缀未必相同，猜错就是"连得上但一直 404"。
        return self._parts.path.rstrip("/")

    def auth_headers(self, **extra: str) -> dict[str, str]:
        """云端出站请求统一的 Bearer 头。

        收敛到一处：四条链路（注册、上传、事件、快照）和两条 WS 都从这里取，
        以后换鉴权方式只改这里，不会漏掉某条链路。
        """
        headers = {"Authorization": f"Bearer {self.token}"}
        headers.update(extra)
        return headers

    def ws_ssl(self, url: str):
        """websockets.connect 的 ssl 参数：按 verify_tls 决定是否校验证书。"""
        return ws_ssl(url, self.verify_tls)

    @property
    def sandbox_root(self) -> str:
        """共享目录的绝对路径（不校验是否存在，交给 Sandbox）。"""
        if not self.root.strip():
            raise ConfigError("缺少共享目录 root")
        return str(Path(self.root).expanduser().resolve())

    # --- 页面展示 -------------------------------------------------------

    def public_dict(self) -> dict:
        """给页面看的配置：不含 token、不含 agent_id。"""
        return {
            "server": self.server,
            "ws_base": self.ws_base,
            "tenant_code": self.tenant_code,
            "root": self.root,
            "name": self.name or "",
            "heartbeat_interval": self.heartbeat_interval,
            "max_concurrent_uploads": self.max_concurrent_uploads,
            "verify_tls": self.verify_tls,
            "log_level": self.log_level,
            "state_dir": str(resolve_state_dir(self)),
            "control_socket": self.control_socket,
            "backend_url": self.backend_url,
            "config_path": str(resolve_config_path(self)),
        }

    def replace(self, **changes: object) -> AgentConfig:
        # 推导出来的 ws_base 不能带进新对象：换 server 时它必须重新推导，
        # 否则 WS 还连在旧域名上，而页面上地址已经显示成新的了。
        if not getattr(self, "_ws_base_configured", False) and "ws_base" not in changes:
            changes["ws_base"] = ""
        updated = replace(self, **changes)
        updated.validate()
        return updated


# --- 路径解析 -----------------------------------------------------------


def project_root() -> Path | None:
    """从本文件向上找 pyproject.toml；wheel 安装时返回 None。"""
    here = Path(__file__).resolve()
    for parent in here.parents[:6]:
        if (parent / "pyproject.toml").is_file():
            return parent
    return None


def default_state_dir() -> Path:
    explicit = os.environ.get(ENV_PREFIX + "STATE_DIR")
    if explicit:
        return Path(explicit).expanduser()
    root = project_root()
    if root is not None:
        return root / ".cloud-agent"
    return Path.home() / ".local" / "state" / "robot-cloud-agent"


def default_config_path() -> Path:
    explicit = os.environ.get(ENV_PREFIX + "CONFIG")
    if explicit:
        return Path(explicit).expanduser()
    root = project_root()
    if root is not None:
        return root / "configs" / "cloud-agent.toml"
    return Path.home() / ".config" / "robot-cloud-agent" / "cloud-agent.toml"


def resolve_state_dir(config: AgentConfig) -> Path:
    return Path(config.state_dir).expanduser() if config.state_dir else default_state_dir()


def resolve_config_path(config: AgentConfig) -> Path:
    if config.config_path:
        return Path(config.config_path).expanduser()
    return default_config_path()


# --- 读取 ---------------------------------------------------------------


def load_config(path: str | os.PathLike[str] | None = None, **overrides: object) -> AgentConfig:
    """读 TOML + 环境变量 + 显式覆盖，返回配置。"""
    data: dict[str, object] = {}

    resolved_path = Path(path).expanduser() if path else None
    if resolved_path is not None:
        if not resolved_path.is_file():
            raise ConfigError(f"配置文件不存在：{resolved_path}")
        with open(resolved_path, "rb") as handle:
            data.update(tomllib.load(handle))
        data["config_path"] = str(resolved_path)

    valid = {f.name for f in fields(AgentConfig)}
    for name in valid:
        env_value = os.environ.get(ENV_PREFIX + name.upper())
        if env_value is not None:
            data[name] = env_value

    # 共享变量名兼容：backend 侧用 ROBOT_CLOUD_AGENT_SOCKET 指控制面，
    # 本进程按字段推导会得到 ..._CONTROL_SOCKET。两个都认，避免部署时
    # 只改一处、结果两端各连各的 socket。
    shared_socket = os.environ.get("ROBOT_CLOUD_AGENT_SOCKET")
    if shared_socket is not None and os.environ.get(ENV_PREFIX + "CONTROL_SOCKET") is None:
        data["control_socket"] = shared_socket

    for key, value in overrides.items():
        if value is not None and key in valid:
            data[key] = value

    # 环境变量是字符串，这里把数值/布尔字段转回来
    for key in ("heartbeat_interval", "open_timeout", "http_timeout"):
        if key in data and isinstance(data[key], str):
            data[key] = float(data[key])
    if "max_concurrent_uploads" in data and isinstance(data["max_concurrent_uploads"], str):
        data["max_concurrent_uploads"] = int(data["max_concurrent_uploads"])
    if "verify_tls" in data and isinstance(data["verify_tls"], str):
        data["verify_tls"] = data["verify_tls"].strip().lower() not in ("0", "false", "no")

    unknown = set(data) - valid
    if unknown:
        raise ConfigError(f"未知的配置项：{', '.join(sorted(unknown))}")

    return AgentConfig(**data)  # type: ignore[arg-type]


# --- 写回 ---------------------------------------------------------------


def _toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    # JSON 字符串转义是 TOML basic string 的子集：引号、反斜杠、换行都能正确表达。
    return json.dumps(str(value), ensure_ascii=False)


def save_config(config: AgentConfig) -> Path:
    """把非敏感项写回 TOML（原子替换，0600）。

    唯一写文件的模块之一：共享目录永远是只读，这条不变量见
    `tests/test_handlers.py::test_no_write_mode_open_in_agent_source`。
    """
    target = resolve_config_path(config)
    target.parent.mkdir(parents=True, exist_ok=True)

    lines = [
        "# 由 cloud-agent 写入；手工编辑也可以，改完重启或在页面上点「重新加载」。",
        "",
    ]
    for name in PERSISTED_FIELDS:
        if name == "ws_base" and not getattr(config, "_ws_base_configured", False):
            # 推导值不落盘：写进去就变成"显式配置"，之后换 server 会一直连旧域名。
            continue
        value = getattr(config, name)
        if value is None:
            continue
        lines.append(f"{name} = {_toml_value(value)}")

    payload = "\n".join(lines) + "\n"
    temporary = target.with_suffix(target.suffix + ".tmp")
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    try:
        target.chmod(0o600)
    except OSError:  # pragma: no cover - 非 POSIX 文件系统
        pass
    return target
