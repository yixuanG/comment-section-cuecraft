"""Windows / WorkBuddy 一键安装辅助脚本（纯标准库，在独立 venv 内运行）。

职责：
1. 若本机尚无 config.toml，从随包模板初始化（已有配置绝不覆盖）；
2. 调用 cuecraft init 初始化仓库外数据目录、Skills 目录与 SQLite Schema v1；
3. 安全备份并合并写入 WorkBuddy 的 mcp.json（标准无 BOM UTF-8，保留其他 MCP 服务）；
4. 使用写入 mcp.json 的完全一致命令执行一次真实 stdio MCP 握手与 get_status 冒烟验收。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any


def _atomic_write_utf8(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".mcp_tmp_", suffix=".json", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def ensure_config_file(config_path: Path, template_path: Path) -> bool:
    """确保配置文件存在；返回 True 表示本次新建，False 表示保留已有配置。"""
    resolved = config_path.expanduser()
    if resolved.is_file():
        return False
    if not template_path.is_file():
        raise FileNotFoundError(f"找不到配置模板：{template_path}")
    resolved.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(template_path, resolved)
    return True


def merge_workbuddy_mcp_json(
    mcp_json_path: Path,
    *,
    server_name: str,
    command: str,
    args: list[str],
    with_connection_origin: bool = False,
) -> tuple[Path, Path | None]:
    """安全备份并合并写入 WorkBuddy mcp.json（保留已有其他 MCP 服务配置）。"""
    target = mcp_json_path.expanduser()
    data: dict[str, Any] = {}
    backup_path: Path | None = None

    if target.is_file():
        raw_text = target.read_text(encoding="utf-8-sig").strip()
        if raw_text:
            try:
                parsed = json.loads(raw_text)
            except ValueError as e:
                raise ValueError(
                    f"现有 WorkBuddy 配置文件不是合法 JSON（{target}），已中止以免覆盖：{e}"
                ) from e
            if not isinstance(parsed, dict):
                raise ValueError(
                    f"现有 WorkBuddy 配置文件顶层必须是 JSON 对象（{target}），已中止以免覆盖"
                )
            data = parsed
        ts = datetime.now().strftime("%Y%m%d%H%M%S")
        backup_path = target.with_name(f"{target.name}.bak.{ts}")
        counter = 1
        while backup_path.exists():
            backup_path = target.with_name(f"{target.name}.bak.{ts}_{counter}")
            counter += 1
        shutil.copyfile(target, backup_path)

    servers = data.get("mcpServers")
    if servers is None:
        servers = {}
        data["mcpServers"] = servers
    elif not isinstance(servers, dict):
        raise ValueError(f"{target} 中的 mcpServers 必须是 JSON 对象")

    entry: dict[str, Any] = {
        "command": command,
        "args": list(args),
    }
    if with_connection_origin:
        entry["connection_origin"] = "environment"
    servers[server_name] = entry

    rendered = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    _atomic_write_utf8(target, rendered)
    return target, backup_path


def run_cli_init(venv_python: Path, config_path: Path) -> str:
    """通过隔离模式调用 cuecraft init，避免受当前工作目录或 Git 仓库影响。"""
    resolved_cfg = config_path.expanduser().resolve()
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    proc = subprocess.run(
        [
            str(venv_python),
            "-I",
            "-m",
            "comment_section_cuecraft.cli",
            "--config",
            str(resolved_cfg),
            "init",
        ],
        cwd=str(resolved_cfg.parent),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"cuecraft init 执行失败（退出码 {proc.returncode}）：{detail}")
    return (proc.stdout or "").strip()


def run_mcp_smoke_test(
    command: str,
    args: list[str],
    *,
    expected_mode: str,
    cwd: Path,
) -> dict[str, Any]:
    """用写入 WorkBuddy 的完全一致命令做真实 stdio 握手、工具清单与 get_status 验收。"""
    requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "workbuddy-installer", "version": "1.0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "get_status", "arguments": {}},
        },
    ]
    raw_in = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in requests).encode("utf-8")
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    proc = subprocess.run(
        [command, *args],
        input=raw_in,
        cwd=str(cwd),
        capture_output=True,
        env=env,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        err_text = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"MCP 服务自检进程异常退出（退出码 {proc.returncode}）：{err_text}")

    lines = [ln for ln in proc.stdout.decode("utf-8").splitlines() if ln.strip()]
    if len(lines) != 3:
        raise RuntimeError(f"MCP 自检响应帧数量异常：期望 3 行，实际 {len(lines)} 行")
    resps = [json.loads(ln) for ln in lines]

    init_res = resps[0].get("result") or {}
    if init_res.get("protocolVersion") != "2025-11-25":
        raise RuntimeError(f"MCP 协议握手版本异常：{init_res!r}")

    tools = (resps[1].get("result") or {}).get("tools") or []
    expected_tools = 13 if expected_mode == "workbench" else 8
    if len(tools) != expected_tools:
        raise RuntimeError(
            f"MCP 工具数量与模式不符：mode={expected_mode} 期望 {expected_tools}，实际 {len(tools)}"
        )

    status_result = resps[2].get("result") or {}
    if status_result.get("isError"):
        raise RuntimeError(f"get_status 返回错误：{status_result}")
    status_obj = json.loads(status_result["content"][0]["text"])
    if not status_obj.get("ready"):
        raise RuntimeError(f"get_status 未就绪：{status_obj}")
    if status_obj.get("mode") != expected_mode:
        raise RuntimeError(f"get_status 模式不符：{status_obj.get('mode')!r} != {expected_mode!r}")

    return {
        "protocol_version": init_res["protocolVersion"],
        "tool_count": len(tools),
        "tool_names": [str(t["name"]) for t in tools],
        "status": status_obj,
    }


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="comment-section-cuecraft Windows / WorkBuddy 安装助手")
    p.add_argument("--venv-python", type=Path, required=True, help="隔离 venv 的 python 可执行文件")
    p.add_argument("--config", type=Path, required=True, help="目标 config.toml 路径")
    p.add_argument(
        "--config-template", type=Path, required=True, help="随包 config.example.toml 路径"
    )
    p.add_argument("--mcp-json", type=Path, required=True, help="WorkBuddy mcp.json 路径")
    p.add_argument("--server-name", default="cuecraft", help="MCP 服务名（默认 cuecraft）")
    p.add_argument(
        "--mode",
        choices=("read-only", "workbench"),
        default="workbench",
        help="权限模式：read-only 或 workbench",
    )
    p.add_argument(
        "--with-connection-origin",
        action="store_true",
        help='写入 "connection_origin": "environment"（WorkBuddy 桌面端排障选项）',
    )
    p.add_argument(
        "--skip-workbuddy-config",
        action="store_true",
        help="仅初始化 venv/配置/库，不改写 WorkBuddy mcp.json",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    ns = _build_parser().parse_args(argv)
    from comment_section_cuecraft import mcp_config

    if not mcp_config.NAME_RE.fullmatch(ns.server_name):
        print(
            f"错误：MCP 服务名不合法（{ns.server_name!r}），须匹配 ^[a-z][a-z0-9-]{{0,31}}$",
            file=sys.stderr,
        )
        return 2

    # 注意：绝不能对 venv 的 python 可执行文件调用 .resolve()，否则会解引用软链脱离 venv！
    venv_py = Path(os.path.abspath(str(ns.venv_python.expanduser())))
    cfg_path = ns.config.expanduser().resolve()

    created_cfg = ensure_config_file(cfg_path, ns.config_template.expanduser().resolve())
    init_output = run_cli_init(venv_py, cfg_path)

    command, args = mcp_config.build_server_command(
        cfg_path,
        mode=ns.mode,
        executable=str(venv_py),
    )

    backup_path: Path | None = None
    wrote_mcp_json: Path | None = None
    if not ns.skip_workbuddy_config:
        wrote_mcp_json, backup_path = merge_workbuddy_mcp_json(
            ns.mcp_json,
            server_name=ns.server_name,
            command=command,
            args=args,
            with_connection_origin=ns.with_connection_origin,
        )

    smoke = run_mcp_smoke_test(
        command,
        args,
        expected_mode=ns.mode,
        cwd=cfg_path.parent,
    )

    print("============================================================")
    print("comment-section-cuecraft MCP 安装与自检已完成")
    print("============================================================")
    print(f"Python 运行环境 : {venv_py}")
    print(
        f"配置文件        : {cfg_path} "
        f"({'本次新建' if created_cfg else '已保留原有配置'})"
    )
    for line in init_output.splitlines():
        if line.strip():
            print(f"初始化输出      : {line.strip()}")
    print(f"MCP 服务名称    : {ns.server_name}")
    print(f"MCP 权限模式    : {ns.mode}（已开放 {smoke['tool_count']} 个工具）")
    if wrote_mcp_json is not None:
        print(f"WorkBuddy 配置  : {wrote_mcp_json}")
        if backup_path is not None:
            print(f"原配置备份      : {backup_path}")
    else:
        snippet = mcp_config.render_mcp_config(
            cfg_path,
            fmt="workbuddy",
            mode=ns.mode,
            name=ns.server_name,
            executable=str(venv_py),
        )
        print("已跳过写入 mcp.json，可手动粘贴以下片段：")
        print(snippet)
    print(
        f"MCP 握手自检    : 通过（protocol={smoke['protocol_version']}，"
        f"ready={smoke['status']['ready']}，分组数={len(smoke['status'].get('profiles') or [])}）"
    )
    print("下一步：重启 WorkBuddy（或在 MCP 设置里刷新服务列表），即可直接调用 cuecraft 工具。")
    if not ns.with_connection_origin:
        print(
            "排障提示：若 WorkBuddy 桌面端提示 tool catalog unavailable，可重新运行安装脚本并追加 "
            "-WithConnectionOrigin 后完全重启 WorkBuddy。"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
