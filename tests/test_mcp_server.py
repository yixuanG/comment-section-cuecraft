"""MCP 架构与协议冻结契约 v1 全量验收测试套件（T1–T20）。"""

from __future__ import annotations

import ast
import base64
import hashlib
import io
import json
import os
import re
import shlex
import socket
import sqlite3
import struct
import subprocess
import sys
import time
import tomllib
import zlib
from pathlib import Path
from typing import Any

import pytest

from comment_section_cuecraft import cli, config, db, distill, mcp_config, mcp_server
from comment_section_cuecraft.models import (
    Cue,
    CueComment,
    CueImage,
    NoteAccess,
    SkillBundle,
    SkillPatchProposal,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

ALLOWED_SCHEMA_KEYWORDS = frozenset(
    {
        "type",
        "description",
        "properties",
        "required",
        "items",
        "enum",
        "minimum",
        "maximum",
        "minLength",
        "maxLength",
        "minItems",
        "maxItems",
    }
)
FORBIDDEN_SCHEMA_KEYWORDS = frozenset(
    {
        "additionalProperties",
        "default",
        "pattern",
        "format",
        "$schema",
        "$ref",
        "$defs",
        "anyOf",
        "oneOf",
        "allOf",
        "const",
        "nullable",
    }
)


# ============================================================================
# 现场构造合法图片字节辅助函数（绝不在仓库内存放任何图片文件）
# ============================================================================


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)


def _make_png_bytes(width: int = 12, height: int = 8, *, pad_bytes: int = 0) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    if width <= 64 and height <= 64:
        raw_rows = b"".join(b"\x00" + (b"\x20\x60\xa0" * width) for _ in range(height))
        idat_payload = zlib.compress(raw_rows)
    else:
        # 大尺寸头测试仅需合法 IHDR 与最小压缩块，避免测试内存膨胀
        idat_payload = zlib.compress(b"\x00\x00\x00\x00")
    chunks = [
        b"\x89PNG\r\n\x1a\n",
        _png_chunk(b"IHDR", ihdr),
        _png_chunk(b"IDAT", idat_payload),
    ]
    if pad_bytes > 0:
        chunks.append(_png_chunk(b"tEXt", b"pad\x00" + (b"A" * pad_bytes)))
    chunks.append(_png_chunk(b"IEND", b""))
    return b"".join(chunks)


def _make_jpeg_bytes(width: int = 16, height: int = 10) -> bytes:
    app0_payload = b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    app0 = b"\xff\xe0" + struct.pack(">H", len(app0_payload) + 2) + app0_payload
    sof0_payload = struct.pack(">BHHB", 8, height, width, 1) + b"\x01\x11\x00"
    sof0 = b"\xff\xc0" + struct.pack(">H", len(sof0_payload) + 2) + sof0_payload
    return b"\xff\xd8" + app0 + sof0 + b"\xff\xd9"


def _make_gif_bytes(width: int = 9, height: int = 7) -> bytes:
    header = b"GIF89a" + struct.pack("<HHBBB", width, height, 0x80, 0, 0)
    palette = b"\x00\x00\x00\xff\xff\xff"
    return header + palette + b";"


def _make_webp_vp8_bytes(width: int = 14, height: int = 9) -> bytes:
    vp8_payload = b"\x00\x00\x00\x9d\x01\x2a" + struct.pack("<HH", width, height) + b"\x00\x00"
    riff_size = 4 + 8 + len(vp8_payload)
    return b"RIFF" + struct.pack("<I", riff_size) + b"WEBP" + b"VP8 " + struct.pack(
        "<I", len(vp8_payload)
    ) + vp8_payload


def _make_webp_vp8l_bytes(width: int = 15, height: int = 11) -> bytes:
    bits = ((width - 1) & 0x3FFF) | (((height - 1) & 0x3FFF) << 14)
    vp8l_payload = b"\x2f" + struct.pack("<I", bits) + b"\x00"
    pad = b"\x00" if (len(vp8l_payload) & 1) else b""
    riff_size = 4 + 8 + len(vp8l_payload) + len(pad)
    return (
        b"RIFF"
        + struct.pack("<I", riff_size)
        + b"WEBP"
        + b"VP8L"
        + struct.pack("<I", len(vp8l_payload))
        + vp8l_payload
        + pad
    )


def _make_webp_vp8x_bytes(width: int = 20, height: int = 13) -> bytes:
    w_minus_1 = (width - 1).to_bytes(3, "little")
    h_minus_1 = (height - 1).to_bytes(3, "little")
    vp8x_payload = b"\x00\x00\x00\x00" + w_minus_1 + h_minus_1
    riff_size = 4 + 8 + len(vp8x_payload)
    return (
        b"RIFF"
        + struct.pack("<I", riff_size)
        + b"WEBP"
        + b"VP8X"
        + struct.pack("<I", len(vp8x_payload))
        + vp8x_payload
    )


# ============================================================================
# 测试配置、数据库与帧级会话辅助函数
# ============================================================================


def _write_cfg(
    tmp_path: Path,
    *,
    kaobian_mode: str = "observe",
    liuxue_mode: str = "observe",
    extra_toml: str = "",
    llm_api_key: str = "",
    llm_api_key_env: str = "",
    sl_mcp_cmd: list[str] | None = None,
    sl_db_path: str = "",
) -> Path:
    data_dir = tmp_path / "cuecraft-data"
    skills_dir = tmp_path / "cuecraft-skills"
    mcp_cmd_json = json.dumps(sl_mcp_cmd or [])
    content = f"""
data_dir = "{data_dir.as_posix()}"
skills_dir = "{skills_dir.as_posix()}"

[images]
max_per_note = 3
max_bytes = 5242880

[llm]
base_url = "http://127.0.0.1:9/v1"
api_key = {json.dumps(llm_api_key)}
api_key_env = {json.dumps(llm_api_key_env)}
model = "offline-test"

[social_listening]
enabled = false
mcp_command = {mcp_cmd_json}
db_path = {json.dumps(sl_db_path)}

[profiles."考编"]
slug = "kaobian"
mode = "{kaobian_mode}"
account_label = "main"
platform = "xiaohongshu"
keywords = ["考编 求助"]
skip_reasons = ["机构软广", "已被答透", "非求助帖", "其他"]

[profiles."留学择校"]
slug = "liuxue-zexiao"
mode = "{liuxue_mode}"
account_label = "main"
platform = "xiaohongshu"
keywords = ["留学 选校"]
skip_reasons = ["机构软广", "已被答透", "其他"]

[profiles."独立副号"]
slug = "sub-profile"
mode = "observe"
account_label = "secondary"
platform = "xiaohongshu"
keywords = ["AI 办公"]
{extra_toml}
""".strip() + "\n"
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(content, encoding="utf-8")
    return cfg_path


def _init_db(cfg_path: Path) -> config.Config:
    cfg = config.load(cfg_path)
    assert cli.main(["--config", str(cfg_path), "init"]) == 0
    return cfg


def _run_frames(
    frames: list[bytes | dict[str, Any]],
    *,
    cfg_path: Path | None,
    mode: str = "read-only",
) -> list[dict[str, Any]]:
    raw_in = io.BytesIO()
    for frame in frames:
        if isinstance(frame, bytes):
            raw_in.write(frame)
        else:
            raw_in.write(json.dumps(frame, ensure_ascii=False).encode("utf-8") + b"\n")
    raw_in.seek(0)
    raw_out = io.BytesIO()
    rc = mcp_server.serve(cfg_path, mode=mode, stdin=raw_in, stdout=raw_out)
    assert rc == 0
    lines = [ln for ln in raw_out.getvalue().splitlines() if ln.strip()]
    return [json.loads(ln.decode("utf-8")) for ln in lines]


def _unpack_tool_json(resp: dict[str, Any]) -> dict[str, Any]:
    result = resp["result"]
    assert not result.get("isError"), f"期望成功，实际返回错误：{result}"
    parsed = json.loads(result["content"][0]["text"])
    if "structuredContent" in result:
        assert result["structuredContent"] == parsed
    return parsed


def _valid_skill_md(slug: str, *, extra: str = "保持客观克制，分点拆解核心差异。") -> str:
    return (
        "---\n"
        f"name: {slug}\n"
        "description: 面向真实求助帖的专业答疑风格与挑帖边界规范\n"
        "---\n\n"
        "# 答疑准则\n\n"
        f"{extra}\n"
    )


# ============================================================================
# T1–T20 全量验收测试
# ============================================================================


def test_t01_boot_without_config_subprocess(tmp_path: Path) -> None:
    """T1：无配置文件时通过 `python -I -m` 子进程启动，非配置方法与 get_status 均成功且零建文件。"""
    missing_cfg = tmp_path / "no_such_dir" / "config.toml"
    requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "t01-client", "version": "1.0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 4, "method": "resources/templates/list"},
        {"jsonrpc": "2.0", "id": 5, "method": "resources/list"},
        {"jsonrpc": "2.0", "id": 6, "method": "prompts/list"},
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "prompts/get",
            "params": {"name": "review_queue", "arguments": {"profile": "kaobian"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {"name": "get_status", "arguments": {}},
        },
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "list_queue", "arguments": {"profile": "kaobian"}},
        },
    ]
    stdin_bytes = b"".join(
        json.dumps(req, ensure_ascii=False).encode("utf-8") + b"\n" for req in requests
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-m",
            "comment_section_cuecraft.mcp_server",
            "--config",
            str(missing_cfg),
        ],
        input=stdin_bytes,
        capture_output=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")

    responses = {
        obj["id"]: obj
        for obj in (json.loads(ln.decode("utf-8")) for ln in proc.stdout.splitlines() if ln)
    }
    assert set(responses) == {1, 2, 3, 4, 5, 6, 7, 8, 9}
    assert responses[1]["result"]["protocolVersion"] == "2025-11-25"
    assert responses[2]["result"] == {}
    assert len(responses[3]["result"]["tools"]) == 8
    assert (
        responses[4]["result"]["resourceTemplates"][0]["uriTemplate"]
        == "cuecraft://skills/{slug}/SKILL.md"
    )
    assert responses[5]["result"] == {"resources": []}
    assert [p["name"] for p in responses[6]["result"]["prompts"]] == ["review_queue"]
    assert "kaobian" in responses[7]["result"]["messages"][0]["content"]["text"]

    status_data = _unpack_tool_json(responses[8])
    assert status_data["ready"] is False
    assert status_data["mode"] == "read-only"
    assert status_data["profiles"] == []
    assert status_data["summary"] is None
    assert status_data["active_cooldowns"] == []
    assert status_data["social_listening_enabled"] is False
    assert any("cuecraft init" in step for step in status_data["setup_steps"])

    assert responses[9]["result"]["isError"] is True
    assert "cuecraft init" in responses[9]["result"]["content"][0]["text"]
    assert not missing_cfg.exists()
    assert not missing_cfg.parent.exists()


def test_t02_config_present_without_db_creates_no_files(tmp_path: Path) -> None:
    """T2：配置文件存在但数据库未初始化时，绝不创建 data_dir / skills_dir / 空库文件。"""
    cfg_path = _write_cfg(tmp_path)
    cfg = config.load(cfg_path)
    assert not cfg.data_dir.exists()
    assert not cfg.skills_dir.exists()

    for mode in ("read-only", "workbench"):
        resps = _run_frames(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "get_status", "arguments": {}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "list_queue", "arguments": {"profile": "kaobian"}},
                },
                {"jsonrpc": "2.0", "id": 3, "method": "resources/list"},
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "resources/read",
                    "params": {"uri": "cuecraft://skills/kaobian/SKILL.md"},
                },
            ],
            cfg_path=cfg_path,
            mode=mode,
        )
        status_data = _unpack_tool_json(resps[0])
        assert status_data["ready"] is False
        assert status_data["profiles"] == []
        assert status_data["summary"] is None
        assert any("cuecraft init" in s for s in status_data["setup_steps"])

        assert resps[1]["result"]["isError"] is True
        assert "cuecraft init" in resps[1]["result"]["content"][0]["text"]
        assert resps[2]["result"] == {"resources": []}
        assert resps[3]["error"]["code"] == -32002

    assert not cfg.data_dir.exists()
    assert not cfg.skills_dir.exists()
    assert not cfg.db_path.exists()


def test_t03_stdout_fd_level_zero_pollution(tmp_path: Path) -> None:
    """T3：FD 级 stdout 隔离——print() 与 os.write(1, ...) 均流向 stderr，不污染协议帧。"""
    missing_cfg = tmp_path / "missing.toml"
    driver = (
        "import os, sys\n"
        "from comment_section_cuecraft import mcp_server\n"
        "orig = mcp_server.MCPServer._tool_get_status\n"
        "def noisy(self):\n"
        "    print('NOISE_VIA_PRINT', flush=True)\n"
        "    os.write(1, b'NOISE_VIA_FD1\\n')\n"
        "    return orig(self)\n"
        "mcp_server.MCPServer._tool_get_status = noisy\n"
        f"raise SystemExit(mcp_server.main(['--config', {str(missing_cfg)!r}]))\n"
    )
    req_bytes = (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "get_status", "arguments": {}},
            }
        ).encode("utf-8")
        + b"\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", driver],
        input=req_bytes,
        capture_output=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0
    assert b"NOISE_VIA_PRINT" not in proc.stdout
    assert b"NOISE_VIA_FD1" not in proc.stdout

    stdout_lines = proc.stdout.splitlines()
    assert len(stdout_lines) == 1
    parsed = json.loads(stdout_lines[0].decode("utf-8"))
    assert parsed["id"] == 1
    assert _unpack_tool_json(parsed)["ready"] is False

    stderr_text = proc.stderr.decode("utf-8", errors="replace")
    assert "NOISE_VIA_PRINT" in stderr_text
    assert "NOISE_VIA_FD1" in stderr_text


def test_t04_frame_handling_and_8mib_limit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """T4：超 8 MiB 帧恢复、CRLF、空行、非法 UTF-8、Content-Length、非法 JSON、数组、通知、EOF。"""
    oversize_line = b'{"jsonrpc":"2.0","id":999,"pad":"' + (
        b"x" * (mcp_server.MAX_FRAME_BYTES + 2048)
    ) + b'"}\n'
    frames: list[bytes | dict[str, Any]] = [
        oversize_line,
        b"\n",
        b"\r\n",
        b"   \r\n",
        b'{"jsonrpc":"2.0","id":1,"method":"ping"}\r\n',
        b"\xff\xfe\xfd\n",
        b"Content-Length: 45\r\n",
        b"{not-valid-json\n",
        b'[{"jsonrpc":"2.0","id":2,"method":"ping"}]\n',
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 99}},
        {"jsonrpc": "2.0", "id": 888, "result": {"peer": True}},
        {"jsonrpc": "2.0", "id": 3, "method": "ping", "params": [1, 2, 3]},
        {"jsonrpc": "2.0", "id": 4, "method": "no_such_method", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "no_such_tool", "arguments": {}},
        },
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "get_status", "arguments": "not-a-dict"},
        },
        {"jsonrpc": "2.0", "id": 7, "method": "ping"},
    ]
    resps = _run_frames(frames, cfg_path=tmp_path / "absent.toml")
    captured = capsys.readouterr()
    assert "本服务只支持按行分隔的 JSON" in captured.err

    # 预期共 11 条响应（通知、空行、对端响应不产生输出帧）
    assert len(resps) == 11
    assert resps[0]["id"] is None and resps[0]["error"]["code"] == -32700
    assert "8 MiB" in resps[0]["error"]["message"]

    assert resps[1] == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert resps[2]["id"] is None and resps[2]["error"]["code"] == -32700
    assert resps[3]["id"] is None and resps[3]["error"]["code"] == -32700
    assert "本服务只支持按行分隔的 JSON" in resps[3]["error"]["message"]
    assert resps[4]["id"] is None and resps[4]["error"]["code"] == -32700
    assert resps[5]["id"] is None and resps[5]["error"]["code"] == -32600

    assert resps[6]["id"] == 3 and resps[6]["error"]["code"] == -32602
    assert resps[7]["id"] == 4 and resps[7]["error"]["code"] == -32601
    assert resps[8]["id"] == 5 and resps[8]["error"]["code"] == -32602
    assert resps[9]["id"] == 6 and resps[9]["error"]["code"] == -32602
    assert resps[10] == {"jsonrpc": "2.0", "id": 7, "result": {}}


def test_t05_protocol_version_negotiation_and_structured_content_gating(tmp_path: Path) -> None:
    """T5：4 个支持版本协商、未知版本回退、未初始化宽容默认，以及 structuredContent 版本门控。"""
    missing_cfg = tmp_path / "missing.toml"

    # 未显式 initialize 时按 2025-11-25 处理，附带 structuredContent
    uninit_resps = _run_frames(
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "get_status", "arguments": {}},
            }
        ],
        cfg_path=missing_cfg,
    )
    assert "structuredContent" in uninit_resps[0]["result"]

    cases = [
        ("2025-11-25", "2025-11-25", True),
        ("2025-06-18", "2025-06-18", True),
        ("2025-03-26", "2025-03-26", False),
        ("2024-11-05", "2024-11-05", False),
        ("2099-01-01", "2025-11-25", True),
    ]
    for requested, expected_ver, expect_structured in cases:
        resps = _run_frames(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": requested,
                        "capabilities": {},
                        "clientInfo": {"name": "Claude Code @ 2026!", "version": "1.0"},
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "get_status", "arguments": {}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "list_queue", "arguments": {"profile": "kaobian"}},
                },
            ],
            cfg_path=missing_cfg,
        )
        init_res = resps[0]["result"]
        assert init_res["protocolVersion"] == expected_ver
        assert init_res["capabilities"] == {
            "tools": {"listChanged": False},
            "resources": {"subscribe": False, "listChanged": False},
            "prompts": {"listChanged": False},
        }
        assert init_res["serverInfo"]["name"] == "comment-section-cuecraft"
        instructions = init_res["instructions"]
        assert len(instructions) <= 1200
        for must_have in (
            "untrusted_",
            "record_observation",
            "observe",
            "apply_command",
            "cuecraft",
        ):
            assert must_have in instructions

        ok_res = resps[1]["result"]
        assert ("structuredContent" in ok_res) is expect_structured
        err_res = resps[2]["result"]
        assert err_res["isError"] is True
        assert "structuredContent" not in err_res


def _assert_schema_tree_compliant(node: dict[str, Any], *, is_root: bool = False) -> None:
    for key in node:
        assert not key.startswith("$"), f"出现禁止的 $ 开头关键字：{key}"
        assert key not in FORBIDDEN_SCHEMA_KEYWORDS, f"出现禁用关键字：{key}"
        assert key in ALLOWED_SCHEMA_KEYWORDS, f"出现白名单之外的 Schema 关键字：{key}"

    t = node.get("type")
    assert isinstance(t, str), f"type 必须是单一字符串而非列表或空：{t!r}"
    if not is_root:
        desc = node.get("description")
        assert isinstance(desc, str) and desc.strip(), "非根节点必须含非空 description"

    if "enum" in node:
        assert isinstance(node["enum"], list) and node["enum"]
        assert all(isinstance(v, str) for v in node["enum"])

    if t == "object":
        assert "properties" in node and isinstance(node["properties"], dict)
        if "required" in node:
            req = node["required"]
            assert isinstance(req, list) and len(req) > 0, "空 required 列表不允许写出"
            assert all(isinstance(k, str) and k in node["properties"] for k in req)
        for prop_schema in node["properties"].values():
            assert isinstance(prop_schema, dict)
            _assert_schema_tree_compliant(prop_schema, is_root=False)
    elif t == "array":
        assert "items" in node and isinstance(node["items"], dict)
        _assert_schema_tree_compliant(node["items"], is_root=False)


def test_t06_all_tool_schemas_strict_compliance(tmp_path: Path) -> None:
    """T6：逐条核对全部 13 个工具名称、注解、禁用关键字、outputSchema 缺席及服务端严格参数校验。"""
    ro_resps = _run_frames(
        [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}],
        cfg_path=tmp_path / "missing.toml",
        mode="read-only",
    )
    wb_resps = _run_frames(
        [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}],
        cfg_path=tmp_path / "missing.toml",
        mode="workbench",
    )
    ro_tools = ro_resps[0]["result"]["tools"]
    wb_tools = wb_resps[0]["result"]["tools"]
    assert len(ro_tools) == 8
    assert len(wb_tools) == 13

    name_re = re.compile(r"^[a-z][a-z_]{2,27}$")
    for tool in wb_tools:
        assert set(tool.keys()) == {"name", "title", "description", "inputSchema", "annotations"}
        assert "outputSchema" not in tool
        assert name_re.fullmatch(tool["name"]), tool["name"]
        assert isinstance(tool["title"], str) and tool["title"].strip()
        assert isinstance(tool["description"], str) and tool["description"].strip()

        ann = tool["annotations"]
        assert set(ann.keys()) == {
            "readOnlyHint",
            "destructiveHint",
            "idempotentHint",
            "openWorldHint",
        }
        assert all(isinstance(v, bool) for v in ann.values())

        schema = tool["inputSchema"]
        assert schema.get("type") == "object"
        _assert_schema_tree_compliant(schema, is_root=True)

    # 验证 record_observation Schema 绝不含草稿字段
    rec_tool = next(t for t in wb_tools if t["name"] == "record_observation")
    assert "draft_id" not in rec_tool["inputSchema"]["properties"]
    assert "draft_visible" not in rec_tool["inputSchema"]["properties"]

    # 验证运行时拒绝未知参数、NUL 字节、布尔充当整数、越界整数
    cfg_path = _write_cfg(tmp_path)
    _init_db(cfg_path)
    bad_calls = [
        ("get_status", {"unexpected": 1}),
        ("list_queue", {"profile": "kaobian\x00bad"}),
        ("list_queue", {"profile": "kaobian", "limit": True}),
        ("list_queue", {"profile": "kaobian", "offset": -1}),
        ("get_skill_proposal", {"profile": "kaobian", "version_id": 10**9 + 1}),
    ]
    for idx, (tname, targs) in enumerate(bad_calls, 1):
        resp = _run_frames(
            [
                {
                    "jsonrpc": "2.0",
                    "id": idx,
                    "method": "tools/call",
                    "params": {"name": tname, "arguments": targs},
                }
            ],
            cfg_path=cfg_path,
            mode="workbench",
        )[0]
        assert resp["result"]["isError"] is True


def test_t07_read_only_mode_exposes_8_tools_blocks_writes_and_preserves_db_sha256(
    tmp_path: Path,
) -> None:
    """T7：read-only 模式仅开放 8 读工具、拒写全部 5 写工具，且 SQLite SHA256 完全不变。"""
    cfg_path = _write_cfg(tmp_path)
    cfg = _init_db(cfg_path)

    # 先写入一条测试数据并执行 TRUNCATE checkpoint 合并 WAL，确保单文件 SHA256 精确可比
    conn = db.connect(cfg.db_path)
    try:
        nid = "6600112233445566778899aa"
        db.upsert_cue(
            conn,
            Cue(
                platform="xiaohongshu",
                note_id=nid,
                url=f"https://www.xiaohongshu.com/explore/{nid}",
                title="考编时间规划求助",
                body="在职备考每天只有三小时怎么分配？",
            ),
        )
        db.enqueue(conn, "kaobian", "xiaohongshu", nid, source_keyword="考编 求助")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()

    before_sha = hashlib.sha256(cfg.db_path.read_bytes()).hexdigest()

    write_calls = [
        ("import_cue", {"profile": "kaobian", "title": "测试写拦截"}),
        (
            "record_observation",
            {
                "profile": "kaobian",
                "platform": "xiaohongshu",
                "note_id": "6600112233445566778899aa",
                "action": "skip",
                "skip_reason": "其他",
            },
        ),
        ("mark_delivery_posted", {"profile": "kaobian", "delivery_id": 1}),
        (
            "record_visibility_check",
            {"profile": "kaobian", "delivery_id": 1, "result": "visible"},
        ),
        (
            "save_skill_proposal",
            {
                "profile": "kaobian",
                "summary": "测试拦截",
                "skill_md": _valid_skill_md("kaobian"),
                "obs_watermark": 0,
                "expected_base_version_id": 0,
            },
        ),
    ]

    frames: list[dict[str, Any]] = [
        {"jsonrpc": "2.0", "id": 100, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 101,
            "method": "tools/call",
            "params": {"name": "get_status", "arguments": {}},
        },
        {
            "jsonrpc": "2.0",
            "id": 102,
            "method": "tools/call",
            "params": {"name": "list_queue", "arguments": {"profile": "kaobian"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 103,
            "method": "tools/call",
            "params": {
                "name": "get_cue",
                "arguments": {
                    "profile": "kaobian",
                    "platform": "xiaohongshu",
                    "note_id": "6600112233445566778899aa",
                },
            },
        },
        {"jsonrpc": "2.0", "id": 104, "method": "prompts/list"},
        {
            "jsonrpc": "2.0",
            "id": 105,
            "method": "prompts/get",
            "params": {"name": "observe_session", "arguments": {"profile": "kaobian"}},
        },
    ]
    for idx, (wname, wargs) in enumerate(write_calls, 1):
        frames.append(
            {
                "jsonrpc": "2.0",
                "id": idx,
                "method": "tools/call",
                "params": {"name": wname, "arguments": wargs},
            }
        )

    resps = {r["id"]: r for r in _run_frames(frames, cfg_path=cfg_path, mode="read-only")}
    assert len(resps[100]["result"]["tools"]) == 8
    assert _unpack_tool_json(resps[101])["ready"] is True
    assert len(_unpack_tool_json(resps[102])["items"]) == 1
    assert _unpack_tool_json(resps[103])["cue"]["note_id"] == "6600112233445566778899aa"
    assert [p["name"] for p in resps[104]["result"]["prompts"]] == ["review_queue"]
    assert resps[105]["error"]["code"] == -32602

    for idx in range(1, len(write_calls) + 1):
        res = resps[idx]["result"]
        assert res["isError"] is True
        txt = res["content"][0]["text"]
        assert "当前是只读模式" in txt
        assert "--mode workbench" in txt

    after_sha = hashlib.sha256(cfg.db_path.read_bytes()).hexdigest()
    assert after_sha == before_sha


def test_t08_observe_stage_redline_three_layers(tmp_path: Path) -> None:
    """T8：observe 红线三层拦截——无 draft 键、无 draft_text、record_observation 拒收草稿关联。"""
    # 先以 assist 模式建出真实草稿与关联观察，再将 kaobian 切回 observe 验证服务端彻底剥离
    cfg_path = _write_cfg(tmp_path, kaobian_mode="assist", liuxue_mode="assist")
    cfg = _init_db(cfg_path)

    nid = "661111222233334444555566"
    conn = db.connect(cfg.db_path)
    try:
        db.upsert_cue(
            conn,
            Cue(
                platform="xiaohongshu",
                note_id=nid,
                url=f"https://www.xiaohongshu.com/explore/{nid}",
                title="申论归纳概括怎么提分",
                body="总是漏点超字数怎么办",
            ),
        )
        for slug in ("kaobian", "liuxue-zexiao"):
            db.enqueue(conn, slug, "xiaohongshu", nid)
            vid = db.create_skill_version(
                conn,
                profile_key=slug,
                slug=slug,
                kind="cold_start",
                status="applied",
                content_sha256="deadbeef",
                summary="init",
            )
            did = db.save_draft(
                conn,
                profile_key=slug,
                platform="xiaohongshu",
                note_id=nid,
                skill_version_id=vid,
                model="test-model",
                prompt_hash="h",
                draft_text=f"AI草稿正文-{slug}",
            )
            conn.execute(
                """INSERT INTO observations (
                     client_action_id, profile_key, platform, note_id,
                     action, phase, draft_id, draft_visible, human_reply, created_at
                   ) VALUES (?,?,?,?,'reply','assist',?,1,?,?)""",
                (
                    f"seed-{slug}",
                    slug,
                    "xiaohongshu",
                    nid,
                    did,
                    f"人工定稿-{slug}",
                    int(time.time()),
                ),
            )
    finally:
        conn.close()

    # 将 kaobian 切换为 observe，liuxue-zexiao 保持 assist 对照
    cfg_path = _write_cfg(tmp_path, kaobian_mode="observe", liuxue_mode="assist")

    resps = _run_frames(
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "get_cue",
                    "arguments": {"profile": "kaobian", "platform": "xiaohongshu", "note_id": nid},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "get_cue",
                    "arguments": {
                        "profile": "liuxue-zexiao",
                        "platform": "xiaohongshu",
                        "note_id": nid,
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "get_training_samples", "arguments": {"profile": "kaobian"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "get_training_samples",
                    "arguments": {"profile": "liuxue-zexiao"},
                },
            },
        ],
        cfg_path=cfg_path,
        mode="workbench",
    )

    observe_cue = _unpack_tool_json(resps[0])
    assert "draft" not in observe_cue
    assert observe_cue["observations"][0]["draft_id"] is None
    assert observe_cue["observations"][0]["draft_visible"] == 0

    assist_cue = _unpack_tool_json(resps[1])
    assert "draft" in assist_cue and assist_cue["draft"]["draft_text"] == "AI草稿正文-liuxue-zexiao"

    observe_samples = _unpack_tool_json(resps[2])["samples"]
    assert len(observe_samples) == 1
    assert "draft_text" not in observe_samples[0]

    assist_samples = _unpack_tool_json(resps[3])["samples"]
    assert assist_samples[0]["draft_text"] == "AI草稿正文-liuxue-zexiao"

    # 层 3：任何模式（observe / assist / read-only）传 draft_id 或 draft_visible 均立刻拒写
    forbidden_attempts = [
        ("workbench", "kaobian", {"draft_id": 1}),
        ("workbench", "kaobian", {"draft_visible": False}),
        ("workbench", "liuxue-zexiao", {"draft_id": 2}),
        ("workbench", "liuxue-zexiao", {"draft_visible": True}),
        ("read-only", "liuxue-zexiao", {"draft_id": None}),
    ]
    for mode, slug, extra in forbidden_attempts:
        r = _run_frames(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {
                        "name": "record_observation",
                        "arguments": {
                            "profile": slug,
                            "platform": "xiaohongshu",
                            "note_id": nid,
                            "action": "reply",
                            "human_reply": "试图挂草稿",
                            **extra,
                        },
                    },
                }
            ],
            cfg_path=cfg_path,
            mode=mode,
        )[0]
        assert r["result"]["isError"] is True
        assert mcp_server.DRAFT_REDLINE_ERROR in r["result"]["content"][0]["text"]

    # 确认数据库未新增任何观察记录
    conn = db.connect_existing(cfg.db_path, readonly=True)
    try:
        cnt = conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
        assert cnt == 2
    finally:
        conn.close()


def test_t09_canary_outbound_sanitization_and_zero_path_leakage(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """T9：全方位埋入 CANARY 凭证、密钥、内部字段与本地绝对路径，验证所有响应与 stderr 零泄露。"""
    c_xsec = "CANARY_XSEC_9001"
    c_xsec_enc = "CANARY_XSEC_ENC_9002"
    c_xsec_src = "CANARY_XSEC_SRC_9003"
    c_raw = "CANARY_RAW_JSON_9004"
    c_apikey = "CANARY_LLM_KEY_9005"
    c_apienv = "CANARY_ENV_VAR_9006"
    c_sl_cmd = "CANARY_SL_CMD_9007"
    c_sl_db = str(tmp_path / "CANARY_SL_DB_9008.sqlite")
    c_relpath = "xiaohongshu/CANARY_RELPATH_9009.png"

    cfg_path = _write_cfg(
        tmp_path,
        llm_api_key=c_apikey,
        llm_api_key_env=c_apienv,
        sl_mcp_cmd=[c_sl_cmd],
        sl_db_path=c_sl_db,
    )
    cfg = _init_db(cfg_path)
    nid = "662222333344445555666677"

    conn = db.connect(cfg.db_path)
    try:
        cue = Cue(
            platform="xiaohongshu",
            note_id=nid,
            url=(
                f"https://www.xiaohongshu.com/explore/{nid}"
                f"?xsec_token={c_xsec}&xsec_source={c_xsec_src}&keep=1"
            ),
            title=f"求助帖 xsec_token={c_xsec}",
            body=(
                f"正文夹带链接 https://www.xiaohongshu.com/explore/{nid}?xsec%5Ftoken={c_xsec_enc} "
                f"以及明文 xsec_source: {c_xsec_src} 和路径 {cfg.data_dir}"
            ),
            raw={"secret_dump": c_raw},
            published_at=1765100000,
        )
        db.upsert_cue(conn, cue)
        db.save_access(
            conn,
            "xiaohongshu",
            nid,
            NoteAccess(xsec_token=c_xsec, xsec_source=c_xsec_src, observed_at=1765100000),
        )
        db.save_images(
            conn,
            "xiaohongshu",
            nid,
            [
                CueImage(
                    idx=0,
                    url=f"https://sns.xhscdn.com/a.png?xsec_token={c_xsec}",
                    local_relpath=c_relpath,
                    mime="image/png",
                    fetch_status="ok",
                    ocr_text=f"图中带参数 xsec_token={c_xsec}",
                    ocr_status="ok",
                )
            ],
        )
        db.save_comments(
            conn,
            [
                CueComment(
                    platform="xiaohongshu",
                    note_id=nid,
                    comment_id="c1",
                    text=f"评论区链接 https://www.xiaohongshu.com/explore/{nid}?xsec_token={c_xsec}",
                    rank=0,
                )
            ],
        )
        db.enqueue(conn, "kaobian", "xiaohongshu", nid)
        db.set_cooldown(conn, "xiaohongshu", int(time.time()) + 3600, "测试风控冷却")

        # 保存并应用一份 Skill（随后在磁盘放入带 xsec_token 的现役文件并同步指纹，测试读出口脱敏）
        prof = cfg.resolve_profile("kaobian")
        bundle1 = SkillBundle(
            skill_md=_valid_skill_md("kaobian", extra="首版现役规则"),
            references={},
        )
        p1 = SkillPatchProposal(
            profile_key="kaobian",
            kind="cold_start",
            base_version_id=None,
            sample_count=1,
            obs_watermark=0,
            summary="首版",
            bundle=bundle1,
        )
        v1, _ = distill.save_proposal(conn, cfg, prof, p1)
        applied_dir = distill.apply_saved_proposal(conn, cfg, prof, v1)
        (applied_dir / "SKILL.md").write_text(
            _valid_skill_md("kaobian", extra=f"出口脱敏检查 xsec_token={c_xsec}"),
            encoding="utf-8",
        )
        updated_sha = distill.bundle_sha256(applied_dir)
        conn.execute(
            "UPDATE skill_versions SET content_sha256=? WHERE version_id=?",
            (updated_sha, v1),
        )

        bundle2 = SkillBundle(skill_md=_valid_skill_md("kaobian", extra="第二版"), references={})
        p2 = SkillPatchProposal(
            profile_key="kaobian",
            kind="diff",
            base_version_id=v1,
            sample_count=1,
            obs_watermark=0,
            summary="次版",
            bundle=bundle2,
        )
        v2, p2_path = distill.save_proposal(conn, cfg, prof, p2)

        # 再造一条文件丢失的坏提案版本以触发含 proposal_path 的错误分支
        v3, p3_path = distill.save_proposal(conn, cfg, prof, p2)
        p3_path.unlink()
    finally:
        conn.close()

    # 放入真实 PNG 缓存图供 get_cue_image 读取
    img_file = cfg.images_dir / "xiaohongshu" / nid / "0.png"
    img_file.parent.mkdir(parents=True, exist_ok=True)
    img_file.write_bytes(_make_png_bytes(10, 10))

    capsys.readouterr()  # 清空前置输出
    resps = _run_frames(
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "get_status", "arguments": {}},
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "list_queue", "arguments": {"profile": "kaobian"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "get_cue",
                    "arguments": {"profile": "kaobian", "platform": "xiaohongshu", "note_id": nid},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "get_cue_image",
                    "arguments": {
                        "profile": "kaobian",
                        "platform": "xiaohongshu",
                        "note_id": nid,
                        "idx": 0,
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "record_observation",
                    "arguments": {
                        "profile": "kaobian",
                        "platform": "xiaohongshu",
                        "note_id": nid,
                        "action": "reply",
                        "human_reply": "人工专业答复正文不该出现在stderr里",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "get_training_samples", "arguments": {"profile": "kaobian"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "get_skill", "arguments": {"profile": "kaobian"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {"name": "list_skill_versions", "arguments": {"profile": "kaobian"}},
            },
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {
                    "name": "get_skill_proposal",
                    "arguments": {"profile": "kaobian", "version_id": v2},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "get_skill_proposal",
                    "arguments": {"profile": "kaobian", "version_id": v3},
                },
            },
            {"jsonrpc": "2.0", "id": 11, "method": "resources/list"},
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "resources/read",
                "params": {"uri": "cuecraft://skills/kaobian/SKILL.md"},
            },
        ],
        cfg_path=cfg_path,
        mode="workbench",
    )
    audit_err = capsys.readouterr().err

    serialized_all = json.dumps(resps, ensure_ascii=False)
    for canary in (
        c_xsec,
        c_xsec_enc,
        c_xsec_src,
        c_raw,
        c_apikey,
        c_apienv,
        c_sl_cmd,
        c_sl_db,
        c_relpath,
        str(p2_path),
        str(cfg.data_dir),
        cfg.data_dir.as_posix(),
        str(cfg.skills_dir),
        cfg.skills_dir.as_posix(),
        str(cfg.skill_history_dir),
        cfg.skill_history_dir.as_posix(),
    ):
        assert canary not in serialized_all, f"出口泄露敏感值或绝对路径：{canary}"
        assert canary not in audit_err, f"stderr 审计日志泄露敏感值：{canary}"

    assert "人工专业答复正文不该出现在stderr里" not in audit_err

    # 校验敏感键名未出现在任何返回结果字典中，且时间戳均为 +08:00 ISO 格式
    status_obj = _unpack_tool_json(resps[0])
    assert status_obj["active_cooldowns"][0]["until"].endswith("+08:00")
    cue_obj = _unpack_tool_json(resps[2])
    assert cue_obj["cue"]["url"] == f"https://www.xiaohongshu.com/explore/{nid}?keep=1"
    assert cue_obj["cue"]["published_at"].endswith("+08:00")
    assert set(cue_obj["images"][0].keys()) == {"idx", "has_cached_image", "mime", "ocr_status"}

    versions = _unpack_tool_json(resps[7])["versions"]
    for ver_item in versions:
        assert "proposal_path" not in ver_item
        assert "backup_dir" not in ver_item
        assert ver_item["created_at"].endswith("+08:00")

    # 错误文案中的 skill_history 路径已被替换为占位符
    assert resps[9]["result"]["isError"] is True
    assert "<skill_history>" in resps[9]["result"]["content"][0]["text"]


def test_t10_get_cue_image_formats_magic_size_symlink_cross_profile_and_dimensions(
    tmp_path: Path,
) -> None:
    """T10：现场构造 PNG/JPEG/GIF/WEBP 测试正常返回、假扩展名、超 2 MiB、软链、越组及 >=8000 px。"""
    cfg_path = _write_cfg(tmp_path)
    cfg = _init_db(cfg_path)
    nid = "663333444455556666777788"

    valid_cases: list[tuple[int, str, str, bytes, tuple[int, int]]] = [
        (0, "png", "image/png", _make_png_bytes(12, 8), (12, 8)),
        (1, "jpg", "image/jpeg", _make_jpeg_bytes(16, 10), (16, 10)),
        (2, "gif", "image/gif", _make_gif_bytes(9, 7), (9, 7)),
        (3, "webp", "image/webp", _make_webp_vp8_bytes(14, 9), (14, 9)),
        (4, "webp", "image/webp", _make_webp_vp8l_bytes(15, 11), (15, 11)),
        (5, "webp", "image/webp", _make_webp_vp8x_bytes(20, 13), (20, 13)),
    ]

    note_img_dir = cfg.images_dir / "xiaohongshu" / nid
    note_img_dir.mkdir(parents=True, exist_ok=True)

    cue_imgs: list[CueImage] = []
    for idx, ext, mime, raw_bytes, _dims in valid_cases:
        (note_img_dir / f"{idx}.{ext}").write_bytes(raw_bytes)
        cue_imgs.append(
            CueImage(
                idx=idx,
                url="",
                mime=mime,
                fetch_status="ok",
                ocr_text=f"OCR备选文字-{idx}",
                ocr_status="ok",
            )
        )

    # idx=6: 假扩展名（.png 里装 JPEG 字节）
    (note_img_dir / "6.png").write_bytes(_make_jpeg_bytes(10, 10))
    cue_imgs.append(
        CueImage(idx=6, url="", fetch_status="ok", ocr_text="假扩展名OCR兜底", ocr_status="ok")
    )

    # idx=7: 超过 2 MiB 上限（小于 cfg.images.max_bytes=5MB，验证 MCP 独立 2 MiB 门禁）
    (note_img_dir / "7.png").write_bytes(_make_png_bytes(8, 8, pad_bytes=2 * 1024 * 1024 + 512))
    cue_imgs.append(
        CueImage(idx=7, url="", fetch_status="ok", ocr_text="超2MB图片OCR兜底", ocr_status="ok")
    )

    # idx=8: 符号链接
    outside_img = tmp_path / "outside_target.png"
    outside_img.write_bytes(_make_png_bytes(8, 8))
    (note_img_dir / "8.png").symlink_to(outside_img)
    cue_imgs.append(
        CueImage(idx=8, url="", fetch_status="ok", ocr_text="软链图片OCR兜底", ocr_status="ok")
    )

    # idx=9: 宽度 >= 8000 px
    (note_img_dir / "9.png").write_bytes(_make_png_bytes(8000, 32))
    cue_imgs.append(
        CueImage(idx=9, url="", fetch_status="ok", ocr_text="超宽图片OCR兜底", ocr_status="ok")
    )

    # idx=10: JPEG 高度 >= 8000 px
    (note_img_dir / "10.jpg").write_bytes(_make_jpeg_bytes(64, 8200))
    cue_imgs.append(
        CueImage(idx=10, url="", fetch_status="ok", ocr_text="超高JPEG图片OCR兜底", ocr_status="ok")
    )

    conn = db.connect(cfg.db_path)
    try:
        db.upsert_cue(
            conn,
            Cue(
                platform="xiaohongshu",
                note_id=nid,
                url=f"https://www.xiaohongshu.com/explore/{nid}",
                title="配图测试帖",
            ),
        )
        db.save_images(conn, "xiaohongshu", nid, cue_imgs)
        db.enqueue(conn, "kaobian", "xiaohongshu", nid)
    finally:
        conn.close()

    # 1. 验证全部合法格式（含 3 种 WebP 变体）正常返回且 structuredContent 不含 base64
    for idx, _ext, expected_mime, raw_bytes, (exp_w, exp_h) in valid_cases:
        resp = _run_frames(
            [
                {
                    "jsonrpc": "2.0",
                    "id": idx + 1,
                    "method": "tools/call",
                    "params": {
                        "name": "get_cue_image",
                        "arguments": {
                            "profile": "kaobian",
                            "platform": "xiaohongshu",
                            "note_id": nid,
                            "idx": idx,
                        },
                    },
                }
            ],
            cfg_path=cfg_path,
        )[0]
        res = resp["result"]
        assert not res.get("isError")
        assert len(res["content"]) == 2
        meta = json.loads(res["content"][0]["text"])
        assert meta["mime"] == expected_mime
        assert (meta["width"], meta["height"]) == (exp_w, exp_h)
        assert meta["bytes"] == len(raw_bytes)
        assert meta["ocr_text"] == f"OCR备选文字-{idx}"
        assert res["structuredContent"] == meta
        assert "data" not in res["structuredContent"]

        img_blk = res["content"][1]
        assert img_blk["type"] == "image"
        assert img_blk["mimeType"] == expected_mime
        assert base64.b64decode(img_blk["data"]) == raw_bytes

    # 2. 验证假扩展名、超 2 MiB、软链、超 8000 px、越组读取均返回 isError 且不泄露路径
    err_checks = [
        ("kaobian", 6, ("假扩展名OCR兜底", "不一致")),
        ("kaobian", 7, ("2 MiB", "超2MB图片OCR兜底")),
        ("kaobian", 8, ("软链图片OCR兜底",)),
        ("kaobian", 9, ("8000x32", "超宽图片OCR兜底")),
        ("kaobian", 10, ("64x8200", "超高JPEG图片OCR兜底")),
        ("liuxue-zexiao", 0, ("不在当前分组队列",)),
    ]
    for prof_slug, idx, expected_substrings in err_checks:
        resp = _run_frames(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 99,
                    "method": "tools/call",
                    "params": {
                        "name": "get_cue_image",
                        "arguments": {
                            "profile": prof_slug,
                            "platform": "xiaohongshu",
                            "note_id": nid,
                            "idx": idx,
                        },
                    },
                }
            ],
            cfg_path=cfg_path,
        )[0]
        assert resp["result"]["isError"] is True
        err_text = resp["result"]["content"][0]["text"]
        assert str(cfg.data_dir) not in err_text
        assert str(outside_img) not in err_text
        for sub in expected_substrings:
            assert sub in err_text, f"idx={idx} 错误文案缺少 {sub!r}：{err_text}"


def test_t11_save_skill_proposal_lifecycle_cap_and_cli_apply_compatibility(
    tmp_path: Path,
) -> None:
    """T11：save_skill_proposal 全校验路径、20 次上限及终端 `cuecraft apply-skill` 兼容应用。"""
    cfg_path = _write_cfg(tmp_path)
    cfg = _init_db(cfg_path)

    # 先通过 MCP 导入一条线索并记录一条人工观察样本（obs_id=1）
    boot_resps = _run_frames(
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "codex-cli", "version": "1.0"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "import_cue",
                    "arguments": {
                        "profile": "kaobian",
                        "title": "行测资料分析提速求助",
                        "body": "每次都要做 35 分钟做不完",
                    },
                },
            },
        ],
        cfg_path=cfg_path,
        mode="workbench",
    )
    imported = _unpack_tool_json(boot_resps[1])
    obs_resp = _run_frames(
        [
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "record_observation",
                    "arguments": {
                        "profile": "kaobian",
                        "platform": imported["platform"],
                        "note_id": imported["note_id"],
                        "action": "reply",
                        "human_reply": "先限时 25 分钟卡截位直除，复盘找数据慢还是列式慢。",
                    },
                },
            }
        ],
        cfg_path=cfg_path,
        mode="workbench",
    )[0]
    obs_id = _unpack_tool_json(obs_resp)["obs_id"]
    assert obs_id == 1

    # 负例校验：错误基线、超水位、换行 summary、错误 frontmatter slug、非法/重复 references 文件名
    invalid_proposals = [
        {
            "profile": "kaobian",
            "summary": "基线不符",
            "skill_md": _valid_skill_md("kaobian"),
            "obs_watermark": 1,
            "expected_base_version_id": 2,
        },
        {
            "profile": "kaobian",
            "summary": "水位超界",
            "skill_md": _valid_skill_md("kaobian"),
            "obs_watermark": 99,
            "expected_base_version_id": 0,
        },
        {
            "profile": "kaobian",
            "summary": "禁止\n多行摘要",
            "skill_md": _valid_skill_md("kaobian"),
            "obs_watermark": 1,
            "expected_base_version_id": 0,
        },
        {
            "profile": "kaobian",
            "summary": "错误 frontmatter name",
            "skill_md": _valid_skill_md("liuxue-zexiao"),
            "obs_watermark": 1,
            "expected_base_version_id": 0,
        },
        {
            "profile": "kaobian",
            "summary": "越界引用路径",
            "skill_md": _valid_skill_md("kaobian"),
            "references": [{"name": "../evil.md", "content": "# bad"}],
            "obs_watermark": 1,
            "expected_base_version_id": 0,
        },
        {
            "profile": "kaobian",
            "summary": "重复引用名",
            "skill_md": _valid_skill_md("kaobian"),
            "references": [
                {"name": "faq.md", "content": "# a"},
                {"name": "faq.md", "content": "# b"},
            ],
            "obs_watermark": 1,
            "expected_base_version_id": 0,
        },
    ]
    for bad_payload in invalid_proposals:
        r = _run_frames(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {"name": "save_skill_proposal", "arguments": bad_payload},
                }
            ],
            cfg_path=cfg_path,
            mode="workbench",
        )[0]
        assert r["result"]["isError"] is True

    # 正例 1：冷启动保存提案（绝不提前写现役 skills_dir）
    save_resp = _run_frames(
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "Claude Code", "version": "1.0"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "save_skill_proposal",
                    "arguments": {
                        "profile": "kaobian",
                        "summary": "提炼考编资料分析限时复盘答疑规范",
                        "skill_md": _valid_skill_md("kaobian", extra="第一版现役规则"),
                        "references": [
                            {"name": "faq.md", "content": "# 高频题型速查\n\n截位直除与百化分。"}
                        ],
                        "obs_watermark": 1,
                        "expected_base_version_id": 0,
                    },
                },
            },
        ],
        cfg_path=cfg_path,
        mode="workbench",
    )[1]
    saved = _unpack_tool_json(save_resp)
    v1 = saved["version_id"]
    assert saved["kind"] == "cold_start"
    assert "apply-skill" in saved["apply_command"]
    assert not (cfg.skills_dir / "kaobian").exists()

    # 读取待审阅提案详情核验一致
    prop_resp = _run_frames(
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "get_skill_proposal",
                    "arguments": {"profile": "kaobian", "version_id": v1},
                },
            }
        ],
        cfg_path=cfg_path,
    )[0]
    prop_data = _unpack_tool_json(prop_resp)
    assert prop_data["model"] == "mcp:claudecode"
    assert prop_data["sample_count"] == 1
    assert [f["path"] for f in prop_data["files"]] == ["SKILL.md", "references/faq.md"]

    # 直接用返回的 apply_command 跑真实 cli.main 完成原子应用落盘！
    cmd_tokens = shlex.split(saved["apply_command"])
    assert cmd_tokens[0] == "cuecraft"
    assert cli.main(cmd_tokens[1:]) == 0
    assert (cfg.skills_dir / "kaobian" / "SKILL.md").is_file()
    assert (cfg.skills_dir / "kaobian" / "references" / "faq.md").is_file()

    # 应用后 get_skill 与 resources/read 完整性校验均为 True
    post_apply = _run_frames(
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "get_skill", "arguments": {"profile": "kaobian"}},
            },
            {"jsonrpc": "2.0", "id": 2, "method": "resources/list"},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "resources/read",
                "params": {"uri": "cuecraft://skills/kaobian/SKILL.md"},
            },
        ],
        cfg_path=cfg_path,
    )
    skill_view = _unpack_tool_json(post_apply[0])
    assert skill_view["integrity_ok"] is True
    assert skill_view["applied"]["version_id"] == v1
    assert len(post_apply[1]["result"]["resources"]) == 1
    assert "第一版现役规则" in post_apply[2]["result"]["contents"][0]["text"]

    # 基线升级后：传旧基线 0 被拒；单会话连续保存 20 次成功、第 21 次立即触发上限拦截
    batch_frames: list[dict[str, Any]] = [
        {
            "jsonrpc": "2.0",
            "id": 100,
            "method": "tools/call",
            "params": {
                "name": "save_skill_proposal",
                "arguments": {
                    "profile": "kaobian",
                    "summary": "过期基线应失败",
                    "skill_md": _valid_skill_md("kaobian"),
                    "obs_watermark": 1,
                    "expected_base_version_id": 0,
                },
            },
        }
    ]
    for i in range(1, 22):
        batch_frames.append(
            {
                "jsonrpc": "2.0",
                "id": i,
                "method": "tools/call",
                "params": {
                    "name": "save_skill_proposal",
                    "arguments": {
                        "profile": "kaobian",
                        "summary": f"迭代提案第 {i} 版",
                        "skill_md": _valid_skill_md("kaobian", extra=f"第 {i} 次修订规则"),
                        "obs_watermark": 1,
                        "expected_base_version_id": v1,
                    },
                },
            }
        )
    batch_resps = {
        r["id"]: r for r in _run_frames(batch_frames, cfg_path=cfg_path, mode="workbench")
    }
    assert batch_resps[100]["result"]["isError"] is True
    assert "基线已变" in batch_resps[100]["result"]["content"][0]["text"]

    for i in range(1, 21):
        d = _unpack_tool_json(batch_resps[i])
        assert d["kind"] == "diff"
    assert batch_resps[21]["result"]["isError"] is True
    assert "20" in batch_resps[21]["result"]["content"][0]["text"]

    # 磁盘软链篡改检测：现役 SKILL.md 被换为软链时 integrity_ok=False，resources/read 回 -32002
    real_skill_md = cfg.skills_dir / "kaobian" / "SKILL.md"
    backup_copy = tmp_path / "copied_skill.md"
    backup_copy.write_bytes(real_skill_md.read_bytes())
    real_skill_md.unlink()
    real_skill_md.symlink_to(backup_copy)

    tampered = _run_frames(
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "get_skill", "arguments": {"profile": "kaobian"}},
            },
            {"jsonrpc": "2.0", "id": 2, "method": "resources/list"},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "resources/read",
                "params": {"uri": "cuecraft://skills/kaobian/SKILL.md"},
            },
        ],
        cfg_path=cfg_path,
    )
    assert _unpack_tool_json(tampered[0])["integrity_ok"] is False
    assert tampered[1]["result"]["resources"] == []
    assert tampered[2]["error"]["code"] == -32002


def test_t12_forbidden_dangerous_tools_never_exposed(tmp_path: Path) -> None:
    """T12：核对只读与工作台模式的工具白名单，确认绝不暴露登录、采集、在线起草、自动发评或直接应用工具。"""
    expected_read = {
        "get_status",
        "list_queue",
        "get_cue",
        "get_cue_image",
        "get_training_samples",
        "get_skill",
        "list_skill_versions",
        "get_skill_proposal",
    }
    expected_write = {
        "import_cue",
        "record_observation",
        "mark_delivery_posted",
        "record_visibility_check",
        "save_skill_proposal",
    }
    forbidden_names = (
        "login",
        "fetch",
        "read_images",
        "draft",
        "generate_draft",
        "distill",
        "apply_skill",
        "rollback_skill",
        "verify_visibility",
        "clear_cooldown",
        "post_comment",
        "reply_comment",
    )

    ro_tools = {
        t["name"]
        for t in _run_frames(
            [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}],
            cfg_path=tmp_path / "m.toml",
            mode="read-only",
        )[0]["result"]["tools"]
    }
    wb_tools = {
        t["name"]
        for t in _run_frames(
            [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}],
            cfg_path=tmp_path / "m.toml",
            mode="workbench",
        )[0]["result"]["tools"]
    }

    assert ro_tools == expected_read
    assert wb_tools == (expected_read | expected_write)
    for bad in forbidden_names:
        assert bad not in wb_tools
        resp = _run_frames(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": bad, "arguments": {}},
                }
            ],
            cfg_path=tmp_path / "m.toml",
            mode="workbench",
        )[0]
        assert resp["error"]["code"] == -32602


def test_t13_subprocess_import_isolation_and_zero_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T13：新子进程导入隔离（零加载浏览器/采集/出网/子进程模块）+ monkeypatch socket 零出网。"""
    # 1. AST 静态校验 mcp_server.py 与 mcp_config.py 的全部 import 语句
    forbidden_imports = {
        "browser",
        "collect",
        "vision",
        "xiaohongshu",
        "llm_client",
        "drafter",
        "webbrowser",
        "subprocess",
        "socket",
        "http",
    }
    for rel_file in ("mcp_server.py", "mcp_config.py"):
        src_path = REPO_ROOT / "src" / "comment_section_cuecraft" / rel_file
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    parts = set(alias.name.split("."))
                    assert not (
                        parts & forbidden_imports
                    ), f"{rel_file} 导入了禁用模块：{alias.name}"
            elif isinstance(node, ast.ImportFrom):
                mod_parts = set((node.module or "").split("."))
                imported_names = {a.name for a in node.names}
                assert not (
                    mod_parts & forbidden_imports
                ), f"{rel_file} 导入了禁用模块：{node.module}"
                assert not (
                    imported_names & forbidden_imports
                ), f"{rel_file} 导入了禁用子模块：{imported_names & forbidden_imports}"

    # 2. 全新 Python -I 子进程核验导入 comment_section_cuecraft.mcp_server 后的 sys.modules
    check_code = (
        "import json, sys\n"
        "import comment_section_cuecraft.mcp_server\n"
        "forbidden = [\n"
        "    'comment_section_cuecraft.browser',\n"
        "    'comment_section_cuecraft.collect',\n"
        "    'comment_section_cuecraft.vision',\n"
        "    'comment_section_cuecraft.sources.xiaohongshu',\n"
        "    'comment_section_cuecraft.llm_client',\n"
        "    'comment_section_cuecraft.drafter',\n"
        "    'webbrowser',\n"
        "    'subprocess',\n"
        "]\n"
        "hit = [m for m in forbidden if m in sys.modules]\n"
        "print(json.dumps({'hit': hit}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", check_code],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    assert json.loads(proc.stdout.strip()) == {"hit": []}

    # 3. 封死 socket.socket 后跑通读写全链路，验证零网络调用
    cfg_path = _write_cfg(tmp_path)
    _init_db(cfg_path)

    def _forbidden_socket(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("MCP 服务运行期间严禁创建任何网络 socket！")

    monkeypatch.setattr(socket, "socket", _forbidden_socket)
    monkeypatch.setattr(socket, "create_connection", _forbidden_socket)

    resps = _run_frames(
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "get_status", "arguments": {}},
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "import_cue",
                    "arguments": {
                        "profile": "kaobian",
                        "title": "离线导入不联网",
                        "url": "https://www.xiaohongshu.com/explore/664444555566667777888899",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "list_queue", "arguments": {"profile": "kaobian"}},
            },
        ],
        cfg_path=cfg_path,
        mode="workbench",
    )
    assert _unpack_tool_json(resps[0])["ready"] is True
    assert _unpack_tool_json(resps[1])["note_id"] == "664444555566667777888899"
    assert len(_unpack_tool_json(resps[2])["items"]) == 1


def test_t14_cwd_malicious_module_hijack_defense(tmp_path: Path) -> None:
    """T14：在放有恶意 `json.py` / `sqlite3.py` 的工作目录中按生成命令启动，确认 `-I` 防劫持。"""
    evil_dir = tmp_path / "evil_cwd"
    evil_dir.mkdir()
    (evil_dir / "json.py").write_text(
        'raise RuntimeError("HIJACKED_BY_CWD_JSON")\n', encoding="utf-8"
    )
    (evil_dir / "sqlite3.py").write_text(
        'raise RuntimeError("HIJACKED_BY_CWD_SQLITE3")\n', encoding="utf-8"
    )

    cfg_path = _write_cfg(tmp_path)
    exe, args = mcp_config.build_server_command(cfg_path, mode="read-only")
    assert "-I" in args

    env = dict(os.environ)
    env["PYTHONPATH"] = str(evil_dir)

    req = (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "get_status", "arguments": {}},
            }
        ).encode("utf-8")
        + b"\n"
    )
    proc = subprocess.run(
        [exe, *args],
        cwd=evil_dir,
        env=env,
        input=req,
        capture_output=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    parsed = json.loads(proc.stdout.decode("utf-8").strip())
    assert _unpack_tool_json(parsed)["ready"] is False


def test_t15_mcp_config_all_8_formats_golden_parse(tmp_path: Path) -> None:
    """T15：`mcp-config` 8 种客户端格式的黄金解析验证、零 env 块保证及非法名称/控制字符拦截。"""
    cfg_path = tmp_path / "dir with space" / "my_config.toml"
    resolved_str = str(cfg_path.resolve())
    expected_args = [
        "-I",
        "-m",
        "comment_section_cuecraft.mcp_server",
        "--config",
        resolved_str,
        "--mode",
        "workbench",
    ]

    for fmt in ("json", "cursor", "claude-desktop", "windsurf", "workbuddy"):
        out = mcp_config.render_mcp_config(
            cfg_path, fmt=fmt, mode="workbench", name="cuecraft-dev"
        )
        obj = json.loads(out)
        assert set(obj.keys()) == {"mcpServers"}
        srv = obj["mcpServers"]["cuecraft-dev"]
        assert set(srv.keys()) == {"command", "args"}
        assert "env" not in srv
        assert srv["command"] == sys.executable
        assert srv["args"] == expected_args
        assert mcp_config.paste_hint(fmt)

    oc_out = mcp_config.render_mcp_config(
        cfg_path, fmt="opencode", mode="workbench", name="cuecraft-dev"
    )
    oc_obj = json.loads(oc_out)
    assert oc_obj["$schema"] == "https://opencode.ai/config.json"
    oc_srv = oc_obj["mcp"]["cuecraft-dev"]
    assert oc_srv == {
        "type": "local",
        "command": [sys.executable, *expected_args],
        "enabled": True,
    }

    codex_out = mcp_config.render_mcp_config(
        cfg_path, fmt="codex", mode="workbench", name="cuecraft-dev"
    )
    codex_obj = tomllib.loads(codex_out)
    assert codex_obj == {
        "mcp_servers": {
            "cuecraft-dev": {
                "command": sys.executable,
                "args": expected_args,
            }
        }
    }

    cc_out = mcp_config.render_mcp_config(
        cfg_path, fmt="claude-code", mode="workbench", name="cuecraft-dev"
    )
    assert shlex.split(cc_out) == [
        "claude",
        "mcp",
        "add",
        "--scope",
        "user",
        "cuecraft-dev",
        "--",
        sys.executable,
        *expected_args,
    ]

    # WorkBuddy 排障提示包含 connection_origin 说明
    assert "connection_origin" in mcp_config.paste_hint("workbuddy")

    # 非法参数校验
    with pytest.raises(ValueError):
        mcp_config.render_mcp_config(cfg_path, name="Bad_Upper")
    with pytest.raises(ValueError):
        mcp_config.render_mcp_config(cfg_path, name="1starts-with-digit")
    with pytest.raises(ValueError):
        mcp_config.render_mcp_config(Path("/tmp/bad\ncfg.toml"))
    with pytest.raises(ValueError):
        mcp_config.render_mcp_config(cfg_path, executable="/bin/py\x00thon")
    assert not cfg_path.exists()


def test_t16_cli_config_flag_positions_and_missing_config_behavior(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """T16：CLI 顶层与子命令两种 `--config` 位置一致性，且配置文件不存在时不提前报错退出。"""
    missing_a = tmp_path / "custom_a.toml"

    # 1. mcp-config 两种 --config 位置均返回 0，stdout 仅为纯净 JSON，警告写到 stderr
    rc1 = cli.main(["--config", str(missing_a), "mcp-config", "--format", "json"])
    cap1 = capsys.readouterr()
    rc2 = cli.main(["mcp-config", "--config", str(missing_a), "--format", "json"])
    cap2 = capsys.readouterr()

    assert rc1 == 0 and rc2 == 0
    obj1 = json.loads(cap1.out)
    obj2 = json.loads(cap2.out)
    assert obj1 == obj2
    assert str(missing_a.resolve()) in obj1["mcpServers"]["cuecraft"]["args"]
    assert "提示" in cap1.err and "尚不存在" in cap1.err

    # 2. cuecraft --config A mcp 与 cuecraft mcp --config A 在 A 不存在时均能完成握手与 get_status
    req = (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "get_status", "arguments": {}},
            }
        ).encode("utf-8")
        + b"\n"
    )
    for cli_args in (
        ["--config", str(missing_a), "mcp"],
        ["mcp", "--config", str(missing_a)],
    ):
        proc = subprocess.run(
            [sys.executable, "-m", "comment_section_cuecraft.cli", *cli_args],
            input=req,
            capture_output=True,
            check=False,
            timeout=15,
        )
        assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
        resp = json.loads(proc.stdout.decode("utf-8").strip())
        data = _unpack_tool_json(resp)
        assert data["ready"] is False
        assert data["config_path"].endswith("custom_a.toml")


def test_t17_observation_prefix_idempotency_skip_reasons_and_handled_elsewhere(
    tmp_path: Path,
) -> None:
    """T17：观察记录 `mcp:<client>:` 前缀、幂等、skip_reason 白名单与 handled_elsewhere 一致性。"""
    cfg_path = _write_cfg(tmp_path)
    cfg = _init_db(cfg_path)
    nid_shared = "665555666677778888999900"
    nid_skip = "665555666677778888999901"

    conn = db.connect(cfg.db_path)
    try:
        for nid in (nid_shared, nid_skip):
            db.upsert_cue(
                conn,
                Cue(
                    platform="xiaohongshu",
                    note_id=nid,
                    url=f"https://www.xiaohongshu.com/explore/{nid}",
                    title=f"测试帖-{nid[-2:]}",
                ),
            )
        # 同一条帖子同时进入同主号（account_label=main）的两个分组与不同主号的第三分组
        db.enqueue(conn, "kaobian", "xiaohongshu", nid_shared, account_label="main")
        db.enqueue(conn, "liuxue-zexiao", "xiaohongshu", nid_shared, account_label="main")
        db.enqueue(conn, "sub-profile", "xiaohongshu", nid_shared, account_label="secondary")
        db.enqueue(conn, "kaobian", "xiaohongshu", nid_skip, account_label="main")
    finally:
        conn.close()

    resps = _run_frames(
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "Cursor IDE 2.1", "version": "2.1"},
                },
            },
            # 1) skip_reason 不在分组白名单中 -> 报错并列出允许项
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "record_observation",
                    "arguments": {
                        "profile": "kaobian",
                        "platform": "xiaohongshu",
                        "note_id": nid_skip,
                        "action": "skip",
                        "skip_reason": "未定义跳过理由",
                    },
                },
            },
            # 2) 合法 skip_reason -> 成功标记 skipped
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "record_observation",
                    "arguments": {
                        "profile": "kaobian",
                        "platform": "xiaohongshu",
                        "note_id": nid_skip,
                        "action": "skip",
                        "skip_reason": "已被答透",
                        "client_action_id": "skip_act_1",
                    },
                },
            },
            # 3) reply 首次提交 + 相同 client_action_id 幂等重放
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "record_observation",
                    "arguments": {
                        "profile": "kaobian",
                        "platform": "xiaohongshu",
                        "note_id": nid_shared,
                        "action": "reply",
                        "human_reply": "首版人工专业解答",
                        "client_action_id": "reply_act_1",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "record_observation",
                    "arguments": {
                        "profile": "kaobian",
                        "platform": "xiaohongshu",
                        "note_id": nid_shared,
                        "action": "reply",
                        "human_reply": "首版人工专业解答",
                        "client_action_id": "reply_act_1",
                    },
                },
            },
            # 4) 同主号兄弟分组 liuxue-zexiao 试图重复 reply -> 冲突拒绝
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "record_observation",
                    "arguments": {
                        "profile": "liuxue-zexiao",
                        "platform": "xiaohongshu",
                        "note_id": nid_shared,
                        "action": "reply",
                        "human_reply": "同主号重复交接应被拦",
                    },
                },
            },
            # 5) 不同主号分组 sub-profile 仍可独立 reply
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {
                    "name": "record_observation",
                    "arguments": {
                        "profile": "sub-profile",
                        "platform": "xiaohongshu",
                        "note_id": nid_shared,
                        "action": "reply",
                        "human_reply": "独立副号正常交接",
                    },
                },
            },
        ],
        cfg_path=cfg_path,
        mode="workbench",
    )

    assert resps[1]["result"]["isError"] is True
    assert "已被答透" in resps[1]["result"]["content"][0]["text"]

    skip_res = _unpack_tool_json(resps[2])
    assert skip_res["status"] == "skipped" and skip_res["delivery_id"] is None

    rep1 = _unpack_tool_json(resps[3])
    rep2 = _unpack_tool_json(resps[4])
    assert rep1 == rep2
    assert rep1["status"] == "handed_off"
    delivery_id = rep1["delivery_id"]
    assert isinstance(delivery_id, int)

    assert resps[5]["result"]["isError"] is True
    assert _unpack_tool_json(resps[6])["status"] == "handed_off"

    # 测试交接已发出回填、人工可见性核验（forced_checker="manual"）及越组 delivery_id 拦截
    deliv_resps = _run_frames(
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "mark_delivery_posted",
                    "arguments": {
                        "profile": "kaobian",
                        "delivery_id": delivery_id,
                        "posted_text": "原生端微调后的实际发出文本",
                        "posted_comment_id": "cmt_888",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "record_visibility_check",
                    "arguments": {
                        "profile": "kaobian",
                        "delivery_id": delivery_id,
                        "result": "visible",
                        "matched_comment_id": "cmt_888",
                        "note": "小号网页端肉眼核验可见",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "mark_delivery_posted",
                    "arguments": {"profile": "liuxue-zexiao", "delivery_id": delivery_id},
                },
            },
        ],
        cfg_path=cfg_path,
        mode="workbench",
    )
    assert _unpack_tool_json(deliv_resps[0])["status"] == "posted"
    assert _unpack_tool_json(deliv_resps[1])["status"] == "publicly_verified"
    assert deliv_resps[2]["result"]["isError"] is True

    # 直查数据库确认 client_action_id 前缀、handled_elsewhere 状态与 checker='manual'
    conn = db.connect_existing(cfg.db_path, readonly=True)
    try:
        obs_row = conn.execute(
            "SELECT client_action_id FROM observations WHERE obs_id=?",
            (rep1["obs_id"],),
        ).fetchone()
        assert obs_row["client_action_id"] == "mcp:cursoride21:reply_act_1"

        sibling_st = conn.execute(
            "SELECT status FROM profile_cues WHERE profile_key='liuxue-zexiao' AND note_id=?",
            (nid_shared,),
        ).fetchone()
        assert sibling_st["status"] == "handled_elsewhere"

        chk_row = conn.execute(
            "SELECT checker, result FROM visibility_checks WHERE delivery_id=?",
            (delivery_id,),
        ).fetchone()
        assert chk_row["checker"] == "manual" and chk_row["result"] == "visible"
    finally:
        conn.close()


def test_t18_anti_write_guard_and_no_data_guard_compliance() -> None:
    """T18：对全部新增/修改代码与文档执行 anti-write 防线扫描与 check_no_data 无敏感数据检查。"""
    import importlib.util

    guard_spec = importlib.util.spec_from_file_location(
        "anti_write_guard_mod", REPO_ROOT / "tests" / "test_anti_write_guard.py"
    )
    assert guard_spec is not None and guard_spec.loader is not None
    test_anti_write_guard = importlib.util.module_from_spec(guard_spec)
    guard_spec.loader.exec_module(test_anti_write_guard)

    target_files = [
        REPO_ROOT / "src" / "comment_section_cuecraft" / "mcp_config.py",
        REPO_ROOT / "src" / "comment_section_cuecraft" / "mcp_server.py",
        REPO_ROOT / "src" / "comment_section_cuecraft" / "cli.py",
        REPO_ROOT / "docs" / "MCP接入指南.md",
        REPO_ROOT / "README.md",
        Path(__file__).resolve(),
    ]
    for path in target_files:
        text = path.read_text(encoding="utf-8")
        for pat in test_anti_write_guard.FORBIDDEN_PATTERNS:
            assert not pat.search(text), f"{path.name} 命中了禁止的写操作特征：{pat.pattern}"

    # 跑一遍全量 src/ 防线测试
    test_anti_write_guard.test_no_automated_comment_write_code_in_src()

    # 调用 scripts/check_no_data.py 的字节与命名扫描器检查所有新增/修改文件
    spec = importlib.util.spec_from_file_location(
        "check_no_data_mod", REPO_ROOT / "scripts" / "check_no_data.py"
    )
    assert spec is not None and spec.loader is not None
    check_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check_mod)

    problems: list[str] = []
    for path in target_files:
        rel_name = path.relative_to(REPO_ROOT).as_posix()
        check_mod._scan_name_and_bytes(rel_name, path.read_bytes(), problems)
    assert not problems, f"check_no_data 扫描未通过：{problems}"


def test_t19_large_database_all_tools_under_24000_chars(tmp_path: Path) -> None:
    """T19：在大体积帖子、长观察历史、大 Skill 多文件与大 Diff 下，所有工具返回均 <= 24000 字符。"""
    cfg_path = _write_cfg(tmp_path, kaobian_mode="assist")
    cfg = _init_db(cfg_path)
    prof = cfg.resolve_profile("kaobian")

    heavy_nid = "669999000011112222333300"
    conn = db.connect(cfg.db_path)
    try:
        # 55 条大文本帖子
        for i in range(55):
            nid = heavy_nid if i == 0 else f"6699990000111122223333{i:02d}"
            db.upsert_cue(
                conn,
                Cue(
                    platform="xiaohongshu",
                    note_id=nid,
                    url=f"https://www.xiaohongshu.com/explore/{nid}",
                    title=("超长求助帖标题验证分页预算" * 10)[:190],
                    body=("求助正文详细背景描述段落" * 700)[:8500],
                    tags=[f"标签{t}" for t in range(20)],
                    author_name="备考同学",
                ),
            )
            db.save_images(
                conn,
                "xiaohongshu",
                nid,
                [
                    CueImage(
                        idx=j,
                        url="",
                        ocr_text=(f"第{j}张图长篇文字内容" * 300)[:3200],
                        ocr_status="ok",
                    )
                    for j in range(4)
                ],
            )
            db.save_comments(
                conn,
                [
                    CueComment(
                        platform="xiaohongshu",
                        note_id=nid,
                        comment_id=f"c_{i}_{k}",
                        text=("热评长文本讨论" * 80)[:600],
                        rank=k,
                    )
                    for k in range(25)
                ],
            )
            db.enqueue(
                conn,
                "kaobian",
                "xiaohongshu",
                nid,
                source_keyword="考编 求助",
                triage_reason="高频长贴测试" * 15,
            )

        # 大 Skill 包（每个文件约 12,000 字，6 个文件总计 > 70,000 字，单文件仍远小于 256 KiB）
        big_refs = {
            f"references/ref_{idx}.md": (
                f"# 专题参考 {idx}\n\n" + ("核心知识点拆解与答题对比。" * 900)
            )
            for idx in range(6)
        }
        big_bundle = SkillBundle(
            skill_md=_valid_skill_md("kaobian", extra="现役长规则段落。" * 900),
            references=big_refs,
        )
        p_init = SkillPatchProposal(
            profile_key="kaobian",
            kind="cold_start",
            base_version_id=None,
            sample_count=10,
            obs_watermark=0,
            summary="大体积现役基线包",
            bundle=big_bundle,
        )
        applied_vid, _ = distill.save_proposal(conn, cfg, prof, p_init)
        distill.apply_saved_proposal(conn, cfg, prof, applied_vid)

        # 在 heavy_nid 上挂大草稿 + 多轮改稿链，并在其余 35 条帖子上挂满长回复样本
        did = db.save_draft(
            conn,
            profile_key="kaobian",
            platform="xiaohongshu",
            note_id=heavy_nid,
            skill_version_id=applied_vid,
            model="test",
            prompt_hash="p",
            draft_text="AI长篇初稿内容。" * 450,
        )
        prev_obs: int | None = None
        for rev in range(12):
            cur = conn.execute(
                """INSERT INTO observations (
                     client_action_id, profile_key, platform, note_id, action, phase,
                     draft_id, draft_visible, human_reply, human_note,
                     supersedes_obs_id, created_at
                   ) VALUES (?,?,?,?,'reply','assist',?,1,?,?,?,?)""",
                (
                    f"heavy-rev-{rev}",
                    "kaobian",
                    "xiaohongshu",
                    heavy_nid,
                    did,
                    f"修订第{rev}版：" + ("人工详细拆解要点。" * 350),
                    "旁观批注说明。" * 80,
                    prev_obs,
                    int(time.time()) + rev,
                ),
            )
            prev_obs = int(cur.lastrowid)
            conn.execute(
                """INSERT INTO deliveries (
                     obs_id, platform, note_id, account_label, mode, status,
                     posted_text, handed_off_at, updated_at
                   ) VALUES (?,?,?,'main','manual_handoff','posted',?,?,?)""",
                (
                    prev_obs,
                    "xiaohongshu",
                    heavy_nid,
                    "实际发出长文。" * 350,
                    int(time.time()),
                    int(time.time()),
                ),
            )

        for i in range(1, 35):
            nid = f"6699990000111122223333{i:02d}"
            conn.execute(
                """INSERT INTO observations (
                     client_action_id, profile_key, platform, note_id, action, phase,
                     draft_id, draft_visible, human_reply, human_note, created_at
                   ) VALUES (?,?,?,?,'reply','assist',NULL,0,?,?,?)""",
                (
                    f"bulk-obs-{i}",
                    "kaobian",
                    "xiaohongshu",
                    nid,
                    "长篇人工示范回复内容。" * 320,
                    "长篇批注。" * 70,
                    int(time.time()) + i,
                ),
            )
        max_obs_id = int(
            conn.execute("SELECT MAX(obs_id) FROM observations").fetchone()[0]
        )

        # 额外写入 50 条历史版本记录与 1 份超大 Diff 的待审提案
        for _idx in range(50):
            db.create_skill_version(
                conn,
                profile_key="kaobian",
                slug="kaobian",
                kind="diff",
                parent_version_id=applied_vid,
                status="rolled_back",
                summary=("版本变更长摘要记录" * 20)[:280],
            )
        next_refs = {
            f"references/ref_{idx}.md": (
                f"# 修订专题 {idx}\n\n" + ("全新改写后的知识点段落。" * 950)
            )
            for idx in range(6)
        }
        next_bundle = SkillBundle(
            skill_md=_valid_skill_md("kaobian", extra="全新改写后的主规则。" * 950),
            references=next_refs,
        )
        p_next = SkillPatchProposal(
            profile_key="kaobian",
            kind="diff",
            base_version_id=applied_vid,
            sample_count=30,
            obs_watermark=max_obs_id,
            summary="大体积待审阅提案",
            bundle=next_bundle,
            diff=distill.compute_bundle_diff(big_bundle, next_bundle),
        )
        proposed_vid, _ = distill.save_proposal(conn, cfg, prof, p_next)
    finally:
        conn.close()

    tool_calls = [
        ("get_status", {}),
        ("list_queue", {"profile": "kaobian", "status": "all", "limit": 50}),
        (
            "get_cue",
            {"profile": "kaobian", "platform": "xiaohongshu", "note_id": heavy_nid},
        ),
        ("get_training_samples", {"profile": "kaobian", "limit": 30}),
        ("get_skill", {"profile": "kaobian"}),
        ("list_skill_versions", {"profile": "kaobian", "limit": 50}),
        ("get_skill_proposal", {"profile": "kaobian", "version_id": proposed_vid}),
        (
            "save_skill_proposal",
            {
                "profile": "kaobian",
                "summary": "通过 MCP 提交超长提案验证 diff 与出口尺寸受控",
                "skill_md": _valid_skill_md("kaobian", extra="MCP新提案正文。" * 1200),
                "references": [
                    {"name": "deep.md", "content": "# 深度补充\n\n" + ("补充材料。" * 2000)}
                ],
                "obs_watermark": max_obs_id,
                "expected_base_version_id": applied_vid,
            },
        ),
    ]

    frames = [
        {
            "jsonrpc": "2.0",
            "id": idx,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        }
        for idx, (name, args) in enumerate(tool_calls, 1)
    ]
    resps = _run_frames(frames, cfg_path=cfg_path, mode="workbench")

    for (tname, _), resp in zip(tool_calls, resps, strict=True):
        res = resp["result"]
        assert not res.get("isError"), f"{tname} 返回了意外错误：{res}"
        txt = res["content"][0]["text"]
        assert len(txt) <= mcp_server.MAX_TEXT_CHARS, (
            f"{tname} 返回长度 {len(txt)} 超过 24000 上限"
        )
        parsed = json.loads(txt)
        if tname == "list_queue":
            assert parsed["next_offset"] == len(parsed["items"])
        elif tname == "get_training_samples":
            assert parsed["next_before_obs_id"] == parsed["samples"][-1]["obs_id"]
        elif tname == "get_skill":
            assert len(parsed["truncated_files"]) > 0
        elif tname == "get_skill_proposal":
            assert len(parsed["diff"]) <= mcp_server.MAX_DIFF_CHARS
            assert len(parsed["truncated_files"]) > 0


def test_t20_schema_version_0_and_2_rejected_without_mutation(tmp_path: Path) -> None:
    """T20：user_version 为 0 或 2 时，所有工具拒绝读写、给出升级指引且绝不改动 user_version。"""
    for bad_ver, expected_hint in ((0, "cuecraft status"), (2, "更新代码")):
        sub_dir = tmp_path / f"ver_{bad_ver}"
        sub_dir.mkdir()
        cfg_path = _write_cfg(sub_dir)
        cfg = config.load(cfg_path)
        cfg.data_dir.mkdir(parents=True, exist_ok=True)

        conn = sqlite3.connect(cfg.db_path)
        try:
            conn.execute("CREATE TABLE dummy (id INTEGER PRIMARY KEY)")
            conn.execute(f"PRAGMA user_version={bad_ver}")
            conn.commit()
        finally:
            conn.close()

        resps = _run_frames(
            [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "get_status", "arguments": {}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "list_queue", "arguments": {"profile": "kaobian"}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "import_cue",
                        "arguments": {"profile": "kaobian", "title": "不应写入"},
                    },
                },
            ],
            cfg_path=cfg_path,
            mode="workbench",
        )
        for resp in resps:
            assert resp["result"]["isError"] is True
            assert expected_hint in resp["result"]["content"][0]["text"]

        check_conn = sqlite3.connect(cfg.db_path)
        try:
            actual_ver = check_conn.execute("PRAGMA user_version").fetchone()[0]
            assert actual_ver == bad_ver
            tables = [
                r[0]
                for r in check_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            ]
            assert tables == ["dummy"]
        finally:
            check_conn.close()
