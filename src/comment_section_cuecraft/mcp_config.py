"""多客户端（Harness）MCP 接入配置片段生成器（纯标准库、零密钥导出、零文件写入）。"""

from __future__ import annotations

import json
import re
import shlex
import sys
from pathlib import Path

from . import config

FORMATS: tuple[str, ...] = (
    "json",
    "claude-code",
    "codex",
    "cursor",
    "claude-desktop",
    "workbuddy",
    "opencode",
    "windsurf",
)
MODES: tuple[str, ...] = ("read-only", "workbench")
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")

_STD_MCP_JSON_FORMATS = frozenset(
    {"json", "cursor", "claude-desktop", "windsurf", "workbuddy"}
)

_PASTE_HINTS: dict[str, str] = {
    "json": "通用 MCP JSON 配置片段，粘贴到客户端配置文件的 mcpServers 字段中。",
    "claude-code": "直接在终端运行上方命令，即可写入 Claude Code 用户级（user scope）MCP 配置。",
    "codex": "粘贴到 ~/.codex/config.toml。",
    "cursor": "粘贴到 ~/.cursor/mcp.json（或项目根目录 .cursor/mcp.json）。",
    "claude-desktop": (
        "粘贴到 Claude Desktop 配置文件 claude_desktop_config.json"
        "（macOS: ~/Library/Application Support/Claude/claude_desktop_config.json；"
        "Windows: %APPDATA%\\Claude\\claude_desktop_config.json）。"
    ),
    "workbuddy": (
        "粘贴到 WorkBuddy 的 MCP 配置（macOS: ~/.workbuddy/mcp.json；"
        "Windows: %USERPROFILE%\\.workbuddy\\mcp.json）；如桌面端报 tool catalog unavailable，"
        '可在该服务配置段补充 "connection_origin": "environment" 后重启客户端。'
    ),
    "opencode": "粘贴到 ~/.config/opencode/opencode.json（或项目根目录 opencode.json）。",
    "windsurf": "粘贴到 ~/.codeium/windsurf/mcp_config.json。",
}


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def build_server_command(
    config_path: Path | None = None,
    *,
    mode: str = "read-only",
    executable: str | None = None,
) -> tuple[str, list[str]]:
    """构造统一的隔离态启动命令 `(exe, args)`，使用 `python -I -m` 防止工作目录模块劫持。"""
    if mode not in MODES:
        raise ValueError(f"不支持的运行模式：{mode!r}（可选：{' / '.join(MODES)}）")

    exe = sys.executable if executable is None else executable
    if not exe or _has_control_chars(exe):
        raise ValueError("Python 可执行文件路径为空或包含非法控制字符")

    target = config.config_path() if config_path is None else Path(config_path)
    resolved_cfg = target.expanduser().resolve()
    resolved_str = str(resolved_cfg)
    if _has_control_chars(resolved_str):
        raise ValueError("配置文件路径包含非法控制字符")

    args = [
        "-I",
        "-m",
        "comment_section_cuecraft.mcp_server",
        "--config",
        resolved_str,
        "--mode",
        mode,
    ]
    return exe, args


def render_mcp_config(
    config_path: Path | None = None,
    *,
    fmt: str = "json",
    mode: str = "read-only",
    name: str = "cuecraft",
    executable: str | None = None,
) -> str:
    """生成指定客户端格式的 MCP 配置文本（绝不输出 env 块或任何密钥，绝不写磁盘）。"""
    if fmt not in FORMATS:
        raise ValueError(f"不支持的配置格式：{fmt!r}（可选：{', '.join(FORMATS)}）")
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise ValueError(
            f"MCP 服务名称不合法（{name!r}）：须匹配 ^[a-z][a-z0-9-]{{0,31}}$"
        )

    exe, args = build_server_command(config_path, mode=mode, executable=executable)

    if fmt in _STD_MCP_JSON_FORMATS:
        payload = {
            "mcpServers": {
                name: {
                    "command": exe,
                    "args": args,
                }
            }
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)

    if fmt == "claude-code":
        return shlex.join(["claude", "mcp", "add", "--scope", "user", name, "--", exe, *args])

    if fmt == "codex":
        toml_args = "[" + ", ".join(json.dumps(item, ensure_ascii=False) for item in args) + "]"
        return (
            f"[mcp_servers.{name}]\n"
            f"command = {json.dumps(exe, ensure_ascii=False)}\n"
            f"args = {toml_args}"
        )

    if fmt == "opencode":
        payload = {
            "$schema": "https://opencode.ai/config.json",
            "mcp": {
                name: {
                    "type": "local",
                    "command": [exe, *args],
                    "enabled": True,
                }
            },
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)

    raise AssertionError(f"未处理的格式：{fmt}")


def paste_hint(fmt: str) -> str:
    """返回指定格式配置片段的粘贴位置提示（仅由 CLI 输出到 stderr）。"""
    if fmt not in _PASTE_HINTS:
        raise ValueError(f"不支持的配置格式：{fmt!r}")
    return _PASTE_HINTS[fmt]
