"""协议契约测试（B 端）。

与平台那份是同一套检查，只是路径与导入不同：两端都读平台仓库的
`contracts/inspection-robot/protocol-frames.json`，而且要求两份 `protocol.py`
逐字节一致。

平台侧文件不在时明确 skip 并说清楚原因（以及用哪个环境变量指过去），
不静默跳过——否则 CI 上少跑一组关键断言也不会有人发现。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from app.cloud_agent.protocol import (
    MAX_FRAME_BYTES,
    PROTOCOL_VERSION,
    CommandName,
    ErrorCode,
    Message,
    MessageType,
    ProtocolError,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
#: 平台契约样例（唯一事实来源）。可用 INSPECTION_ROBOT_CONTRACT_FILE 覆盖。
CONTRACT_PATH = Path(
    os.environ.get(
        "INSPECTION_ROBOT_CONTRACT_FILE",
        REPO_ROOT.parent.parent
        / "tingfeng"
        / "contracts"
        / "inspection-robot"
        / "protocol-frames.json",
    )
)
OWN_COPY = REPO_ROOT / "app" / "cloud_agent" / "protocol.py"
#: 平台侧实现。本地开发目录里通常是兄弟目录；CI 用环境变量指过去。
SERVER_COPY = Path(
    os.environ.get(
        "INSPECTION_ROBOT_PROTOCOL",
        REPO_ROOT.parent.parent
        / "tingfeng"
        / "backend"
        / "app"
        / "inspection_robot"
        / "protocol.py",
    )
)

pytestmark = pytest.mark.no_database


if not CONTRACT_PATH.is_file():
    pytest.skip(
        f"平台契约样例不存在：{CONTRACT_PATH}。"
        "只部署机器人一侧时会跳过；"
        "把 INSPECTION_ROBOT_CONTRACT_FILE 指到 "
        "tingfeng/contracts/inspection-robot/protocol-frames.json 后重跑。",
        allow_module_level=True,
    )

CONTRACT = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
FRAMES = CONTRACT["frames"]
FRAME_IDS = [case["name"] for case in FRAMES]


def test_protocol_copy_is_identical():
    if not SERVER_COPY.is_file():
        pytest.skip(
            f"平台侧 protocol.py 不存在：{SERVER_COPY}。"
            "本轮跳过逐字节比对（黄金样例仍然会跑）；"
            "把 INSPECTION_ROBOT_PROTOCOL 指到 "
            "tingfeng/backend/app/inspection_robot/protocol.py 后重跑。"
        )

    assert OWN_COPY.read_bytes() == SERVER_COPY.read_bytes(), (
        "机器人侧与平台侧的 protocol.py 已经不一致。改协议时两边要一起改，"
        "或者先把 contracts/inspection-robot/protocol-frames.json 改对再同步两份实现。"
    )


def test_contract_version_matches_code():
    assert CONTRACT["protocol_version"] == PROTOCOL_VERSION
    assert CONTRACT["max_frame_bytes"] == MAX_FRAME_BYTES


def test_contract_covers_every_command_the_platform_sends():
    """18 个黄金帧里必须覆盖平台会下发的全部 camera 命令（含 preset.list / stream.stop）。

    这条断言是为了防止契约文件悄悄退回旧版本（旧源只有 16 个帧）。
    """
    used = {case["frame"].get("command") for case in FRAMES}
    expected = {
        CommandName.CAMERA_STREAM_START.value,
        CommandName.CAMERA_STREAM_STOP.value,
        CommandName.CAMERA_PTZ.value,
        CommandName.CAMERA_PRESET_LIST.value,
        CommandName.CAMERA_PRESET_GOTO.value,
        CommandName.CAMERA_SNAPSHOT.value,
    }
    assert expected <= used
    assert len(FRAMES) >= 18


@pytest.mark.parametrize("case", FRAMES, ids=FRAME_IDS)
def test_golden_frame_roundtrip(case):
    raw = json.dumps(case["frame"], ensure_ascii=False)
    message = Message.parse(raw)

    assert message.v == PROTOCOL_VERSION
    assert message.type.value == case["frame"]["type"]
    assert message.id == case["frame"]["id"]
    assert json.loads(message.to_json()) == case["frame"]


@pytest.mark.parametrize("case", FRAMES, ids=FRAME_IDS)
def test_golden_command_names_are_known(case):
    command = case["frame"].get("command")
    if command is not None:
        assert command in {item.value for item in CommandName}


@pytest.mark.parametrize("case", CONTRACT["rejected"], ids=[c["name"] for c in CONTRACT["rejected"]])
def test_rejected_frames(case):
    with pytest.raises(ProtocolError, match=case["error_contains"]):
        Message.parse(json.dumps(case["frame"]))


def test_unknown_command_parses_but_is_not_dispatchable():
    raw = json.dumps({"v": 1, "type": "command", "id": "x", "command": "run_command"})
    message = Message.parse(raw)

    assert message.command == "run_command"
    assert message.command_name is None


def test_command_helpers_build_expected_shapes():
    command = Message.command_frame(CommandName.PING, {"echo": 1}, id="fixed")
    body = json.loads(command.to_json())
    assert body["command"] == "ping"
    assert body["payload"] == {"echo": 1}

    result = Message.result_frame("fixed", {"entries": []})
    assert json.loads(result.to_json())["ok"] is True

    error = Message.error_frame("fixed", ErrorCode.FORBIDDEN, "nope")
    assert json.loads(error.to_json())["error"]["code"] == "forbidden"


def test_oversized_frame_is_rejected():
    huge = {"v": 1, "type": "command", "id": "x", "payload": {"blob": "a" * MAX_FRAME_BYTES}}
    with pytest.raises(ProtocolError, match="too large"):
        Message.parse(json.dumps(huge).encode())


def test_non_utf8_bytes_are_rejected():
    with pytest.raises(ProtocolError, match="utf-8"):
        Message.parse(b"\xff\xfe\x00")


def test_malformed_json_is_rejected():
    with pytest.raises(ProtocolError, match="malformed json"):
        Message.parse("{not json")


def test_message_type_enum_matches_contract():
    used = {case["frame"]["type"] for case in FRAMES}
    assert used <= {item.value for item in MessageType}
