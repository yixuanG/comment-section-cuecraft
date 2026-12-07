"""检查仓库里有没有误带数据文件、缓存图片、登录信息或密钥。提交与 CI 前运行。"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

FORBIDDEN_SUFFIXES = {
    ".db",
    ".sqlite",
    ".sqlite3",
    ".mp3",
    ".mp4",
    ".m4a",
    ".wav",
    ".flv",
    ".p12",
    ".pem",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".heic",
}
FORBIDDEN_NAMES = re.compile(
    r"(^|/)(config\.toml|\.env(\..*)?|[^/]*cookies?[^/]*\.(txt|json|sqlite|db|dat))$",
    re.I,
)
NETSCAPE_COOKIE = re.compile(
    r"^(#HttpOnly_)?[^\s#][^\t]*\t(TRUE|FALSE)\t[^\t]*\t(TRUE|FALSE)\t\d*\t[^\t]+\t.*$"
)
ALLOWED = {"scripts/check_no_data.py", "tests/test_check_no_data.py"}
SECRET_PATTERNS = re.compile(
    r"(SESSDATA|bili_jct|sessionid|sessionid_ss|web_session|a1|ttwid|passport_csrf_token)"
    r"\s*[=:]\s*['\"]?[A-Za-z0-9%_\-]{16,}"
    r"|xsec_token\s*[=:]\s*['\"]?[A-Za-z0-9%_\-+/=]{16,}"
    r"|sk-[A-Za-z0-9]{20,}"
    r"|gh[pous]_[A-Za-z0-9]{30,}"
)
MAX_BYTES = 2_000_000


def _scan_bytes(name: str, data: bytes, problems: list[str]) -> None:
    if len(data) > MAX_BYTES:
        problems.append(f"{name}：超过 2MB，确认不是数据文件")
        return
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return
    for i, line in enumerate(text.splitlines(), 1):
        if NETSCAPE_COOKIE.match(line):
            problems.append(f"{name}:{i}：像是浏览器导出的 cookie 文件")
            break
        if SECRET_PATTERNS.search(line):
            problems.append(f"{name}:{i}：像是登录信息、xsec_token 或密钥")


def _scan_name_and_bytes(
    name: str, data: bytes, problems: list[str], *, label: str | None = None
) -> None:
    if name in ALLOWED:
        return
    display = label or name
    path = Path(name)
    if path.suffix.lower() in FORBIDDEN_SUFFIXES or FORBIDDEN_NAMES.search(name):
        problems.append(f"{display}：这类数据/图片/配置文件不能进仓库")
        return
    _scan_bytes(display, data, problems)


def _git_blob(spec: str) -> bytes | None:
    proc = subprocess.run(["git", "cat-file", "-p", spec], capture_output=True)
    if proc.returncode != 0:
        return None
    return proc.stdout


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    staged_only = "--staged" in args
    ref_range: str | None = None
    for idx, a in enumerate(args):
        if a == "--range" and idx + 1 < len(args):
            ref_range = args[idx + 1]

    problems: list[str] = []

    if ref_range:
        # 扫描待推送提交范围内的所有变更对象
        rev_proc = subprocess.run(
            ["git", "rev-list", ref_range],
            capture_output=True,
            text=True,
            check=True,
        )
        seen_blobs: set[tuple[str, str]] = set()
        for commit in filter(None, rev_proc.stdout.splitlines()):
            diff_proc = subprocess.run(
                ["git", "diff-tree", "--no-commit-id", "--name-status", "-r", "-z", commit],
                capture_output=True,
                check=True,
            )
            tokens = diff_proc.stdout.decode().split("\0")
            i = 0
            while i + 1 < len(tokens):
                status = tokens[i]
                name = tokens[i + 1]
                i += 2
                if not name or status.startswith("D"):
                    continue
                if status.startswith(("R", "C")) and i < len(tokens):
                    name = tokens[i]
                    i += 1
                key = (commit, name)
                if key in seen_blobs:
                    continue
                seen_blobs.add(key)
                blob = _git_blob(f"{commit}:{name}")
                if blob is not None:
                    _scan_name_and_bytes(name, blob, problems, label=f"{name}@{commit[:8]}")
    elif staged_only:
        staged_files = (
            subprocess.run(
                ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"],
                capture_output=True,
                check=True,
            )
            .stdout.decode()
            .split("\0")
        )
        for name in filter(None, staged_files):
            blob = _git_blob(f":{name}")
            if blob is not None:
                _scan_name_and_bytes(name, blob, problems)
    else:
        cached = (
            subprocess.run(
                ["git", "ls-files", "-z", "--cached"],
                capture_output=True,
                check=True,
            )
            .stdout.decode()
            .split("\0")
        )
        others = (
            subprocess.run(
                ["git", "ls-files", "-z", "--others", "--exclude-standard"],
                capture_output=True,
                check=True,
            )
            .stdout.decode()
            .split("\0")
        )
        checked_paths: set[str] = set()
        for name in filter(None, cached):
            checked_paths.add(name)
            blob = _git_blob(f":{name}")
            if blob is not None:
                _scan_name_and_bytes(name, blob, problems)
            path = Path(name)
            if path.is_file():
                wt_bytes = path.read_bytes()
                if blob is None or wt_bytes != blob:
                    _scan_name_and_bytes(name, wt_bytes, problems)
        for name in filter(None, others):
            if name in checked_paths:
                continue
            path = Path(name)
            if path.is_file():
                _scan_name_and_bytes(name, path.read_bytes(), problems)

    for p in problems:
        print(p)
    if problems:
        print(f"\n发现 {len(problems)} 处问题。数据和登录信息请放在配置里的 data_dir 下。")
        return 1
    print("没有发现数据文件、图片缓存或登录信息。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
