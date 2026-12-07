"""构建 Windows / WorkBuddy 离线一键交付 ZIP 包（输出到 gitignore 的 dist/ 目录）。"""

from __future__ import annotations

import argparse
import hashlib
import subprocess
import tempfile
import tomllib
import urllib.request
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = REPO_ROOT / "dist" / "comment-section-cuecraft-windows-mcp.zip"
BUNDLE_TOP_DIR = "comment-section-cuecraft-windows-mcp"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _load_locked_filelock_wheel(uv_lock_path: Path) -> tuple[str, str, str]:
    """从 uv.lock 提取锁定版 filelock 的 (filename, url, sha256)。"""
    with uv_lock_path.open("rb") as f:
        lock = tomllib.load(f)
    for pkg in lock.get("package") or []:
        if pkg.get("name") == "filelock":
            wheels = pkg.get("wheels") or []
            for whl in wheels:
                url = str(whl.get("url") or "")
                raw_hash = str(whl.get("hash") or "")
                if url.endswith("-py3-none-any.whl") and raw_hash.startswith("sha256:"):
                    filename = url.rsplit("/", 1)[-1]
                    return filename, url, raw_hash.split(":", 1)[1]
    raise RuntimeError(f"在 {uv_lock_path} 中未找到 filelock 的 py3-none-any wheel 记录")


def _fetch_filelock_wheel(dest_dir: Path, *, local_wheel: Path | None = None) -> Path:
    filename, url, expected_sha = _load_locked_filelock_wheel(REPO_ROOT / "uv.lock")
    target = dest_dir / filename
    if local_wheel is not None:
        data = local_wheel.read_bytes()
    else:
        with urllib.request.urlopen(url, timeout=30) as resp:  # noqa: S310
            data = resp.read()
    actual_sha = _sha256_bytes(data)
    if actual_sha != expected_sha:
        raise RuntimeError(
            f"filelock wheel SHA256 校验失败：期望 {expected_sha}，实际 {actual_sha}"
        )
    target.write_bytes(data)
    return target


def _to_crlf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")


def _write_zip_bytes(zf: zipfile.ZipFile, arcname: str, data: bytes) -> None:
    info = zipfile.ZipInfo(arcname, date_time=(2026, 12, 7, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o644 << 16
    zf.writestr(info, data)


def build_windows_zip(
    output_path: Path = DEFAULT_OUTPUT,
    *,
    filelock_wheel: Path | None = None,
) -> Path:
    """构建完整 Windows 离线交付 ZIP 并返回输出路径。"""
    pkg_win_dir = REPO_ROOT / "packaging" / "windows"
    ps1_src = pkg_win_dir / "install_workbuddy.ps1"
    bat_src = pkg_win_dir / "install_workbuddy.bat"
    helper_src = pkg_win_dir / "installer_helper.py"
    readme_win_src = pkg_win_dir / "README_WINDOWS.md"
    cfg_example_src = REPO_ROOT / "config.example.toml"
    mcp_doc_src = REPO_ROOT / "docs" / "MCP接入指南.md"
    license_src = REPO_ROOT / "LICENSE"

    for required in (
        ps1_src,
        bat_src,
        helper_src,
        readme_win_src,
        cfg_example_src,
        mcp_doc_src,
        license_src,
    ):
        if not required.is_file():
            raise FileNotFoundError(f"缺少交付包源文件：{required}")

    output_path = output_path.expanduser().resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="cuecraft-win-bundle-") as td:
        wheels_dir = Path(td) / "wheels"
        wheels_dir.mkdir()

        subprocess.run(
            ["uv", "build", "--wheel", "--out-dir", str(wheels_dir)],
            cwd=REPO_ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
        app_wheels = sorted(wheels_dir.glob("comment_section_cuecraft-*.whl"))
        if len(app_wheels) != 1:
            raise RuntimeError(f"预期构建 1 个主包 wheel，实际：{app_wheels}")
        app_wheel = app_wheels[0]

        dep_wheel = _fetch_filelock_wheel(wheels_dir, local_wheel=filelock_wheel)

        # Windows PowerShell 5.1 必须以 UTF-8 with BOM + CRLF 读取含中文的 .ps1 文件
        ps1_bytes = ("\ufeff" + _to_crlf(ps1_src.read_text(encoding="utf-8"))).encode("utf-8")
        bat_bytes = _to_crlf(bat_src.read_text(encoding="utf-8")).encode("utf-8")

        tmp_zip = output_path.with_suffix(".zip.tmp")
        try:
            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                _write_zip_bytes(zf, f"{BUNDLE_TOP_DIR}/install_workbuddy.ps1", ps1_bytes)
                _write_zip_bytes(zf, f"{BUNDLE_TOP_DIR}/install_workbuddy.bat", bat_bytes)
                _write_zip_bytes(
                    zf,
                    f"{BUNDLE_TOP_DIR}/installer_helper.py",
                    helper_src.read_bytes(),
                )
                _write_zip_bytes(
                    zf,
                    f"{BUNDLE_TOP_DIR}/README_WINDOWS.md",
                    readme_win_src.read_bytes(),
                )
                _write_zip_bytes(
                    zf,
                    f"{BUNDLE_TOP_DIR}/config.example.toml",
                    cfg_example_src.read_bytes(),
                )
                _write_zip_bytes(
                    zf,
                    f"{BUNDLE_TOP_DIR}/LICENSE",
                    license_src.read_bytes(),
                )
                _write_zip_bytes(
                    zf,
                    f"{BUNDLE_TOP_DIR}/docs/MCP接入指南.md",
                    mcp_doc_src.read_bytes(),
                )
                _write_zip_bytes(
                    zf,
                    f"{BUNDLE_TOP_DIR}/wheels/{app_wheel.name}",
                    app_wheel.read_bytes(),
                )
                _write_zip_bytes(
                    zf,
                    f"{BUNDLE_TOP_DIR}/wheels/{dep_wheel.name}",
                    dep_wheel.read_bytes(),
                )
            tmp_zip.replace(output_path)
        except BaseException:
            tmp_zip.unlink(missing_ok=True)
            raise

    return output_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建 Windows / WorkBuddy 离线一键交付 ZIP 包")
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f"输出 ZIP 路径（默认：{DEFAULT_OUTPUT}）",
    )
    parser.add_argument(
        "--filelock-wheel",
        type=Path,
        default=None,
        help="可选：直接指定本地 filelock-*.whl 避免联网下载",
    )
    ns = parser.parse_args(argv)
    out = build_windows_zip(ns.output, filelock_wheel=ns.filelock_wheel)
    sha = _sha256_bytes(out.read_bytes())
    print(f"已生成 Windows 交付包：{out}")
    print(f"大小：{out.stat().st_size} 字节 | SHA256：{sha}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
