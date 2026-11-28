"""配置推导测试。

平台把 HTTP 与 WS 拆成两个可独立配置的前缀：`server` 决定 `http_base`，
`ws_base` 留空时等于 `http_base`（拼 WS 地址时才换成 ws/wss）。写错这里不会报错，
只会表现为"能连上但上传 404"或"一直重连旧域名"——所以必须测。
"""

from __future__ import annotations

import pytest

from app.cloud_agent.config import (
    MEDIA_PATH,
    WS_PATH,
    AgentConfig,
    ConfigError,
    load_config,
    save_config,
)

pytestmark = pytest.mark.no_database


@pytest.mark.parametrize(
    ("server", "base", "ws_scheme"),
    [
        # 只配 server：http 与 ws 都指向域名根，WS 路径由平台固定
        ("https://inspection.example.com", "https://inspection.example.com", "wss"),
        ("https://inspection.example.com/", "https://inspection.example.com", "wss"),
        ("ws://127.0.0.1:8000", "http://127.0.0.1:8000", "ws"),
        ("http://127.0.0.1:8000/", "http://127.0.0.1:8000", "ws"),
        # server 带路径前缀：前缀原样保留（不再从 URL 里切 WS 路径）
        ("https://example.com/robot", "https://example.com/robot", "wss"),
    ],
)
def test_url_derivation_from_server_only(server, base, ws_scheme):
    config = AgentConfig(server=server, token="t", root="/tmp")

    assert config.http_base == base
    # ws_base 等于 http_base（显式配置之前一直跟着 server 走）
    assert config.ws_base == base
    expected_ws = f"{ws_scheme}://{base.split('://', 1)[1]}{WS_PATH}"
    assert config.ws_url == expected_ws
    assert config.media_ws_url == f"{expected_ws}{MEDIA_PATH}"


@pytest.mark.parametrize(
    ("server", "ws_base", "expected_base", "expected_ws"),
    [
        # 两者前缀不同：各自独立，互不推导
        ("https://example.com/api", "wss://example.com/ws",
         "wss://example.com/ws", "wss://example.com/ws"),
        # ws_base 写 http(s) 也认，拼 WS 地址时才换协议
        ("https://example.com/api", "https://example.com/v2",
         "https://example.com/v2", "wss://example.com/v2"),
        # 末尾斜杠归一
        ("https://example.com", "wss://ws.example.com/robot/",
         "wss://ws.example.com/robot", "wss://ws.example.com/robot"),
    ],
)
def test_ws_base_override(server, ws_base, expected_base, expected_ws):
    config = AgentConfig(server=server, ws_base=ws_base, token="t", root="/tmp")

    assert config.ws_base == expected_base
    assert config.http_base == AgentConfig(server=server).http_base
    assert config.ws_url == f"{expected_ws}{WS_PATH}"


def test_bad_scheme_is_reported():
    config = AgentConfig(server="ftp://host", token="t", root="/tmp")
    with pytest.raises(ConfigError):
        _ = config.http_base


def test_bad_ws_base_scheme_is_reported():
    with pytest.raises(ConfigError, match="ws_base"):
        AgentConfig(server="https://x", ws_base="ftp://x/ws").validate()


def test_ws_base_follows_server_until_explicitly_configured():
    """没显式配过 ws_base 时换 server，WS 必须跟着换，不能留在旧域名上。"""
    config = AgentConfig(server="https://old.example.com")
    assert config.ws_url.startswith("wss://old.example.com")

    config.server = "https://new.example.com"
    assert config.ws_url.startswith("wss://new.example.com")

    # 显式配过就不能被换 server 改掉：那是用户刻意拆开的前缀
    pinned = AgentConfig(server="https://old.example.com", ws_base="wss://ws.example.com/robot")
    pinned.server = "https://new.example.com"
    assert pinned.ws_url.startswith("wss://ws.example.com/robot/ws/inspection-robot/agent")


def test_replace_recomputes_derived_ws_base(tmp_path):
    """页面改地址走 replace()：推导出来的 ws_base 不能跟着旧对象带过去。"""
    config = AgentConfig(server="https://old.example.com")
    updated = config.replace(server="https://new.example.com")

    assert updated.ws_base == "https://new.example.com"
    assert updated.ws_url.startswith("wss://new.example.com")


def test_validate_does_not_require_credentials():
    """server / token / root 由 ensure_credentials 补（它能读本地凭据文件）。

    所以 validate() 不该因为"参数没给"就拒绝——否则"只填一次地址、之后无参数启动"
    这条路走不通。
    """
    AgentConfig().validate()


def test_validate_still_rejects_a_bad_scheme():
    with pytest.raises(ConfigError):
        AgentConfig(server="ftp://host").validate()


def test_concurrency_must_be_positive():
    with pytest.raises(ConfigError):
        AgentConfig(server="https://x", token="t", root="/tmp", max_concurrent_uploads=0).validate()


def test_load_from_toml_and_env(tmp_path, monkeypatch):
    config_file = tmp_path / "agent.toml"
    config_file.write_text(
        'server = "https://from-file.example.com"\nroot = "/srv/share"\n'
        'token = "from-file"\nmax_concurrent_uploads = 2\n'
        'tenant_code = "file-tenant"\nws_base = "wss://ws.from-file.example.com/robot"\n',
        encoding="utf-8",
    )

    config = load_config(str(config_file))
    assert config.server.endswith("from-file.example.com")
    assert config.max_concurrent_uploads == 2
    assert config.tenant_code == "file-tenant"
    assert config.ws_base == "wss://ws.from-file.example.com/robot"

    monkeypatch.setenv("ROBOT_CLOUD_AGENT_TOKEN", "from-env")
    monkeypatch.setenv("ROBOT_CLOUD_AGENT_HEARTBEAT_INTERVAL", "5")
    monkeypatch.setenv("ROBOT_CLOUD_AGENT_TENANT_CODE", "env-tenant")
    monkeypatch.setenv("ROBOT_CLOUD_AGENT_WS_BASE", "wss://ws.from-env.example.com")
    config = load_config(str(config_file))
    assert config.token == "from-env"
    assert config.heartbeat_interval == 5.0
    assert config.tenant_code == "env-tenant"
    assert config.ws_base == "wss://ws.from-env.example.com"

    # 命令行（显式覆盖）优先于环境变量
    config = load_config(
        str(config_file), token="from-cli", tenant_code="cli-tenant", ws_base="wss://ws.from-cli"
    )
    assert config.token == "from-cli"
    assert config.tenant_code == "cli-tenant"
    assert config.ws_base == "wss://ws.from-cli"


def test_derived_ws_base_is_not_persisted(tmp_path):
    """推导值不写进 TOML：写进去就变"显式配置"，换 server 后会一直连旧域名。"""
    config = AgentConfig(
        server="https://inspection.example.com",
        tenant_code="acme",
        config_path=str(tmp_path / "cloud-agent.toml"),
    )
    path = save_config(config)
    text = path.read_text(encoding="utf-8")

    assert 'tenant_code = "acme"' in text
    assert "ws_base" not in text

    # 显式配置的才落盘
    pinned = AgentConfig(
        server="https://inspection.example.com",
        ws_base="wss://ws.example.com/robot",
        config_path=str(tmp_path / "pinned.toml"),
    )
    pinned_path = save_config(pinned)
    assert 'ws_base = "wss://ws.example.com/robot"' in pinned_path.read_text(encoding="utf-8")


def test_unknown_key_in_file_is_rejected(tmp_path):
    config_file = tmp_path / "bad.toml"
    config_file.write_text('server = "https://x"\nunknown_key = 1\n', encoding="utf-8")

    with pytest.raises(ConfigError, match="未知的配置项"):
        load_config(str(config_file))


def test_shipped_example_toml_parses():
    """示例配置必须能被 tomllib 解析：曾经 backend_url 写了两遍，TOML 直接报重复键。"""
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "configs" / "cloud-agent.toml.example"
    assert path.is_file(), f"示例配置不存在：{path}"

    config = load_config(str(path))

    assert config.tenant_code == "acme"
    # 示例里没写 ws_base：它等于 http_base，拼 WS 地址时才变成 wss
    assert config.ws_base == "https://inspection.example.com"
    assert config.ws_url == "wss://inspection.example.com/ws/inspection-robot/agent"


def test_missing_config_file_is_reported(tmp_path):
    with pytest.raises(ConfigError, match="配置文件不存在"):
        load_config(str(tmp_path / "nope.toml"))


def test_shared_socket_env_name_is_honored(monkeypatch):
    """backend 用 ROBOT_CLOUD_AGENT_SOCKET；本进程按字段推导是 ..._CONTROL_SOCKET。

    部署时只改一处也必须让两端连同一个 socket，否则页面永远是「不可达」。
    """
    monkeypatch.setenv("ROBOT_CLOUD_AGENT_SOCKET", "/tmp/shared.sock")
    assert load_config().control_socket == "/tmp/shared.sock"

    monkeypatch.setenv("ROBOT_CLOUD_AGENT_CONTROL_SOCKET", "/tmp/specific.sock")
    assert load_config().control_socket == "/tmp/specific.sock"


def test_auth_headers_is_the_only_place_that_builds_bearer():
    config = AgentConfig(server="https://x", token="rma_x")

    assert config.auth_headers() == {"Authorization": "Bearer rma_x"}
    assert config.auth_headers(**{"Content-Type": "application/json"}) == {
        "Authorization": "Bearer rma_x",
        "Content-Type": "application/json",
    }
