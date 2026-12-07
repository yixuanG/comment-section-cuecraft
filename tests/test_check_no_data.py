"""测试 scripts/check_no_data.py 能否拦住数据文件、Cookie 和密钥。"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "check_no_data.py"
_HAS_GIT = shutil.which("git") is not None


def _check(tmp_path: Path, files: dict[str, str]) -> tuple[int, str]:
    if not _HAS_GIT:
        pytest.skip("环境里没有 git 命令")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    for name, text in files.items():
        f = tmp_path / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    r = subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return r.returncode, r.stdout


def test_netscape_cookie_caught(tmp_path: Path) -> None:
    line = "\t".join([".example.invalid", "TRUE", "/", "FALSE", "1999999999", "name", "value"])
    code, out = _check(tmp_path, {"nested/xhs.txt": line + "\n"})
    assert code == 1 and "cookie" in out


def test_secret_token_caught(tmp_path: Path) -> None:
    code, out = _check(tmp_path, {"leak.txt": "web_session=abcdef0123456789abcdef\n"})
    assert code == 1 and "登录信息" in out


def test_xsec_token_and_image_files_caught(tmp_path: Path) -> None:
    code1, _ = _check(tmp_path, {"note.txt": "xsec_token=ABcDef1234567890_+/=\n"})
    assert code1 == 1
    code2, _ = _check(tmp_path, {"cache/0.webp": "fake"})
    assert code2 == 1


def test_source_file_with_cookie_in_name_is_fine(tmp_path: Path) -> None:
    code, out = _check(tmp_path, {"nested/cookie_helper.py": "x = 1\n"})
    assert code == 0, out


def test_cookie_data_file_caught(tmp_path: Path) -> None:
    code, _ = _check(tmp_path, {"data/cookies.json": "{}\n"})
    assert code == 1


def test_script_importable() -> None:
    spec = importlib.util.spec_from_file_location("check_no_data", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert callable(mod.main)
