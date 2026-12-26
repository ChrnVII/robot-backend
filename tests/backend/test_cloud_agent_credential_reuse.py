"""重新注册后新凭据覆盖旧内存 token、轮换并发防覆盖回归测试（不依赖 PostgreSQL）。"""
from __future__ import annotations

import httpx
import pytest

from app.cloud_agent import enroll as enroll_mod
from app.cloud_agent.agent import CloudAgent
from app.cloud_agent.config import AgentConfig
from app.cloud_agent.credentials import Credentials
from app.cloud_agent.enroll import rotate


def _config(tmp_path) -> AgentConfig:
    cfg = AgentConfig()
    cfg.server = "http://cloud.test:8001"
    cfg.tenant_code = "TINGFENG-DEMO"
    cfg.root = str(tmp_path)
    cfg.token = "old-revoked-token"
    cfg.agent_id = "old-agent-code"
    cfg.state_dir = str(tmp_path / "state")
    return cfg


@pytest.mark.no_database
def test_apply_credentials_overrides_stale_nonempty_token(tmp_path):
    cfg = _config(tmp_path)
    agent = CloudAgent(cfg)
    # 新注册下发的新身份：即使内存里还留着旧的非空 token，也必须覆盖
    agent._apply_credentials(
        Credentials(
            server=cfg.server,
            token="brand-new-token",
            agent_id="brand-new-code",
            root=str(tmp_path),
            instance_id="inst-2",
            tenant_code="TINGFENG-DEMO",
        )
    )
    assert cfg.token == "brand-new-token"
    assert cfg.agent_id == "brand-new-code"
    assert cfg.instance_id == "inst-2"


@pytest.mark.no_database
async def test_start_enrollment_sends_machine_hostname_not_custom_name(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    cfg.name = "一号车间机器人"
    captured: dict = {}

    class DummyClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    async def fake_post(client, url, payload):
        captured["payload"] = payload
        return httpx.Response(202, json={"status": "pending", "pending_id": "p-1", "hint": ""})

    monkeypatch.setattr(enroll_mod, "_client", lambda config: DummyClient())
    monkeypatch.setattr(enroll_mod, "_post", fake_post)

    result = await enroll_mod.start_enrollment(cfg)
    assert result.pending_id == "p-1"
    import socket

    assert captured["payload"]["hostname"] == socket.gethostname()


@pytest.mark.no_database
async def test_rotate_aborts_disk_write_when_token_updated_in_flight(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    saved: list = []

    class FakeAsyncClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json):
            # 模拟请求在途时，另一个「立即注册」流程已经把新 token 写进了内存
            cfg.token = "concurrent-new-token"
            return httpx.Response(200, json={"token": "rotated-from-old"})

    monkeypatch.setattr(enroll_mod, "_client", lambda config: FakeAsyncClient())
    monkeypatch.setattr(enroll_mod, "save", lambda config, cred: saved.append(cred))

    outcome = await rotate(cfg)
    assert outcome.ok is False
    assert outcome.code == "superseded"
    assert saved == []  # 绝不能用旧 token 轮换出的 token 覆盖磁盘新凭据
    assert cfg.token == "concurrent-new-token"


@pytest.mark.no_database
async def test_rotate_saves_normally_when_token_unchanged(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    saved: list = []

    class FakeAsyncClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json):
            return httpx.Response(200, json={"token": "rotated-token-ok"})

    monkeypatch.setattr(enroll_mod, "_client", lambda config: FakeAsyncClient())
    monkeypatch.setattr(enroll_mod, "save", lambda config, cred: saved.append(cred))

    outcome = await rotate(cfg)
    assert outcome.ok is True and outcome.token == "rotated-token-ok"
    assert len(saved) == 1 and saved[0].token == "rotated-token-ok"
