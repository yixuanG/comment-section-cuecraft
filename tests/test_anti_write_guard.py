"""阶段 1/2 防线测试：扫描 src/ 确保仓库内绝不引入自动发评或键盘注入写操作。"""

from __future__ import annotations

import re
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1] / "src"

FORBIDDEN_PATTERNS = (
    re.compile(r"/comment/post"),
    re.compile(r"Input\.insertText"),
    re.compile(r"Input\.dispatchKeyEvent"),
    re.compile(r"postApiSnsWebV1CommentPost"),
)


def test_no_automated_comment_write_code_in_src() -> None:
    violations: list[str] = []
    for path in sorted(SRC_DIR.rglob("*")):
        if not path.is_file() or path.suffix not in {".py", ".js", ".ts", ".html"}:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for idx, line in enumerate(text.splitlines(), 1):
            for pat in FORBIDDEN_PATTERNS:
                if pat.search(line):
                    violations.append(f"{path.relative_to(SRC_DIR)}:{idx}: 命中 {pat.pattern}")
    assert not violations, "检测到禁止的自动发评/写操作代码：\n" + "\n".join(violations)
