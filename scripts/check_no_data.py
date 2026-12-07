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


def main() -> int:
    files = (
        subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            capture_output=True,
            check=True,
        )
        .stdout.decode()
        .split("\0")
    )
    problems: list[str] = []
    for name in filter(None, files):
        if name in ALLOWED:
            continue
        path = Path(name)
        if not path.is_file():
            continue
        if path.suffix.lower() in FORBIDDEN_SUFFIXES or FORBIDDEN_NAMES.search(name):
            problems.append(f"{name}：这类数据/图片/配置文件不能进仓库")
            continue
        if path.stat().st_size > MAX_BYTES:
            problems.append(f"{name}：超过 2MB，确认不是数据文件")
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for i, line in enumerate(text.splitlines(), 1):
            if NETSCAPE_COOKIE.match(line):
                problems.append(f"{name}:{i}：像是浏览器导出的 cookie 文件")
                break
            if SECRET_PATTERNS.search(line):
                problems.append(f"{name}:{i}：像是登录信息、xsec_token 或密钥")
    for p in problems:
        print(p)
    if problems:
        print(f"\n发现 {len(problems)} 处问题。数据和登录信息请放在配置里的 data_dir 下。")
        return 1
    print("没有发现数据文件、图片缓存或登录信息。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
