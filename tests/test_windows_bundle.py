"""Windows / WorkBuddy 一键安装助手与离线交付 ZIP 结构测试。"""

from __future__ import annotations

import importlib.util
import json
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
HELPER_PATH = REPO_ROOT / "packaging" / "windows" / "installer_helper.py"
BUILDER_PATH = REPO_ROOT / "scripts" / "build_windows_zip.py"


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_installer_helper_end_to_end_preserves_existing_mcp_servers_and_runs_smoke(
    tmp_path: Path,
) -> None:
    """验证安装助手可初始化配置/库、安全备份并合并 mcp.json（无 BOM）、通过真实 MCP 握手自检。"""
    helper = _load_module("cuecraft_win_installer_helper", HELPER_PATH)

    # 使用隔离的 data_dir 模板（避免写到真实用户家目录）
    tpl = tmp_path / "config.example.toml"
    data_dir = (tmp_path / "cuecraft-data").as_posix()
    skills_dir = (tmp_path / "cuecraft-skills").as_posix()
    tpl.write_text(
        f'data_dir = "{data_dir}"\n'
        f'skills_dir = "{skills_dir}"\n'
        '\n[profiles."考编"]\n'
        'slug = "kaobian"\n'
        'mode = "observe"\n'
        'platform = "xiaohongshu"\n'
        'keywords = ["省考"]\n',
        encoding="utf-8",
    )

    cfg_path = tmp_path / "cfg" / "config.toml"
    mcp_json = tmp_path / ".workbuddy" / "mcp.json"
    mcp_json.parent.mkdir(parents=True, exist_ok=True)
    # 故意写带 UTF-8 BOM 且已有其他 MCP 服务的 mcp.json，验证无损保留与无 BOM 回写
    existing = {"mcpServers": {"other-tool": {"command": "echo", "args": ["ok"]}}}
    mcp_json.write_bytes(b"\xef\xbb\xbf" + json.dumps(existing).encode("utf-8"))

    rc = helper.main(
        [
            "--venv-python",
            sys.executable,
            "--config",
            str(cfg_path),
            "--config-template",
            str(tpl),
            "--mcp-json",
            str(mcp_json),
            "--server-name",
            "cuecraft",
            "--mode",
            "workbench",
        ]
    )
    assert rc == 0
    assert cfg_path.is_file()
    assert (tmp_path / "cuecraft-data" / "cuecraft.db").is_file()

    # 检查备份与无 BOM 合并结果
    backups = list(mcp_json.parent.glob("mcp.json.bak.*"))
    assert len(backups) == 1
    raw_written = mcp_json.read_bytes()
    assert not raw_written.startswith(b"\xef\xbb\xbf")
    merged = json.loads(raw_written.decode("utf-8"))
    assert merged["mcpServers"]["other-tool"] == {"command": "echo", "args": ["ok"]}
    cue_entry = merged["mcpServers"]["cuecraft"]
    assert cue_entry["command"] == str(Path(sys.executable))
    assert cue_entry["args"][:3] == ["-I", "-m", "comment_section_cuecraft.mcp_server"]
    assert "--mode" in cue_entry["args"] and "workbench" in cue_entry["args"]
    assert "connection_origin" not in cue_entry

    # 二次运行：已有 config.toml 绝不被覆盖，且支持追加 connection_origin 与切换 read-only
    cfg_path.write_text(
        cfg_path.read_text(encoding="utf-8") + "\n# user-custom-marker\n",
        encoding="utf-8",
    )
    rc2 = helper.main(
        [
            "--venv-python",
            sys.executable,
            "--config",
            str(cfg_path),
            "--config-template",
            str(tpl),
            "--mcp-json",
            str(mcp_json),
            "--server-name",
            "cuecraft",
            "--mode",
            "read-only",
            "--with-connection-origin",
        ]
    )
    assert rc2 == 0
    assert "# user-custom-marker" in cfg_path.read_text(encoding="utf-8")
    merged2 = json.loads(mcp_json.read_text(encoding="utf-8"))
    assert merged2["mcpServers"]["cuecraft"]["connection_origin"] == "environment"
    assert "read-only" in merged2["mcpServers"]["cuecraft"]["args"]


def test_installer_helper_refuses_corrupt_mcp_json_without_clobbering(tmp_path: Path) -> None:
    """已有 mcp.json 损坏时拒绝覆盖，保护用户配置。"""
    helper = _load_module("cuecraft_win_installer_helper_err", HELPER_PATH)
    mcp_json = tmp_path / "mcp.json"
    mcp_json.write_text("{broken json", encoding="utf-8")
    with pytest.raises(ValueError, match="不是合法 JSON"):
        helper.merge_workbuddy_mcp_json(
            mcp_json,
            server_name="cuecraft",
            command="python.exe",
            args=["-I"],
        )
    assert mcp_json.read_text(encoding="utf-8") == "{broken json"


def test_build_windows_zip_offline_with_fake_locked_wheel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 build_windows_zip 输出完整目录结构、PS1 带 UTF-8 BOM+CRLF、BAT 带 CRLF。"""
    builder = _load_module("cuecraft_win_zip_builder", BUILDER_PATH)

    fake_dep = tmp_path / "filelock-4.3.3-py3-none-any.whl"
    fake_bytes = b"PK\x05\x06" + (b"\x00" * 18)
    fake_dep.write_bytes(fake_bytes)
    fake_sha = builder._sha256_bytes(fake_bytes)
    monkeypatch.setattr(
        builder,
        "_load_locked_filelock_wheel",
        lambda _p: (fake_dep.name, "https://example.invalid/filelock.whl", fake_sha),
    )

    out_zip = tmp_path / "out" / "cuecraft-win.zip"
    built = builder.build_windows_zip(out_zip, filelock_wheel=fake_dep)
    assert built == out_zip.resolve()

    with zipfile.ZipFile(built, "r") as zf:
        names = set(zf.namelist())
        top = builder.BUNDLE_TOP_DIR
        assert f"{top}/install_workbuddy.ps1" in names
        assert f"{top}/install_workbuddy.bat" in names
        assert f"{top}/installer_helper.py" in names
        assert f"{top}/README_WINDOWS.md" in names
        assert f"{top}/config.example.toml" in names
        assert f"{top}/LICENSE" in names
        assert f"{top}/docs/MCP接入指南.md" in names
        assert f"{top}/wheels/{fake_dep.name}" in names
        assert any(
            n.startswith(f"{top}/wheels/comment_section_cuecraft-") and n.endswith(".whl")
            for n in names
        )

        ps1_raw = zf.read(f"{top}/install_workbuddy.ps1")
        assert ps1_raw.startswith(b"\xef\xbb\xbf")
        assert b"\r\n" in ps1_raw
        assert b"\n" not in ps1_raw.replace(b"\r\n", b"")

        bat_raw = zf.read(f"{top}/install_workbuddy.bat")
        assert not bat_raw.startswith(b"\xef\xbb\xbf")
        assert b"\r\n" in bat_raw
        assert b"\n" not in bat_raw.replace(b"\r\n", b"")
