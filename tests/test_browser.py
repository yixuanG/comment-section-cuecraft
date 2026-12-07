"""纯标准库 CDP 浏览器驱动单元测试（不启动真实浏览器）。"""

from __future__ import annotations

import base64
import json
from typing import Any

import pytest

from comment_section_cuecraft import browser
from comment_section_cuecraft.errors import BrowserError, ToolMissing


class _FakeWS:
    def __init__(self, events: list[dict[str, Any]], bodies: dict[str, str] | None = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self._queue: list[str] = [json.dumps(e) for e in events]
        self._bodies = bodies or {}

    def send(self, text: str) -> None:
        msg = json.loads(text)
        self.sent.append(msg)
        mid = msg.get("id")
        method = msg.get("method")
        if mid == 0:
            return
        if method == "Network.getResponseBody":
            rid = (msg.get("params") or {}).get("requestId", "")
            body = self._bodies.get(rid, "")
            self._queue.insert(
                0,
                json.dumps(
                    {
                        "id": mid,
                        "result": {
                            "body": base64.b64encode(body.encode("utf-8")).decode("ascii"),
                            "base64Encoded": True,
                        },
                    }
                ),
            )
        elif method == "Runtime.evaluate":
            expr = (msg.get("params") or {}).get("expression", "")
            val = "https://www.xiaohongshu.com/search_result" if expr == "location.href" else "null"
            self._queue.insert(0, json.dumps({"id": mid, "result": {"result": {"value": val}}}))
        else:
            self._queue.insert(0, json.dumps({"id": mid, "result": {}}))

    def recv(self, timeout: float) -> str | None:
        if self._queue:
            return self._queue.pop(0)
        return None

    def close(self) -> None:
        pass


def test_find_browser_rejects_missing_configured_path(tmp_path) -> None:
    missing = tmp_path / "does-not-exist-chrome"
    with pytest.raises(ToolMissing, match="不存在"):
        browser.find_browser(str(missing))


def test_page_responses_verify_superseded_and_clear() -> None:
    events = [
        {
            "method": "Network.requestWillBeSent",
            "params": {
                "requestId": "r1",
                "request": {
                    "url": "https://edith.xiaohongshu.com/api/sns/web/v1/search/notes?p=1",
                    "method": "POST",
                    "postData": '{"sort":"time_descending","note_type":0}',
                },
            },
        },
        {
            "method": "Network.responseReceived",
            "params": {
                "requestId": "r1",
                "response": {"status": 200, "headers": {}},
            },
        },
        {"method": "Network.loadingFinished", "params": {"requestId": "r1"}},
        {
            "method": "Network.requestWillBeSent",
            "params": {
                "requestId": "r2",
                "request": {"url": "https://edith.xiaohongshu.com/api/sns/web/v1/search/notes?p=2"},
            },
        },
        {
            "method": "Network.responseReceived",
            "params": {
                "requestId": "r2",
                "response": {"status": 461, "headers": {"VerifyType": "102"}},
            },
        },
        {"method": "Network.loadingFinished", "params": {"requestId": "r2"}},
    ]
    ws = _FakeWS(
        events,
        bodies={
            "r1": json.dumps({"code": 0, "data": {"items": [{"id": "old"}]}}),
            "r2": json.dumps({"code": 300017, "msg": "verify"}),
        },
    )
    page = browser.Page(ws)  # type: ignore[arg-type]
    # 排干事件到 Page 缓存
    page.wait(0.05)
    got = page.responses("/search/notes", settle=0.0)
    assert len(got) == 2
    assert got[0]["superseded"] is True
    assert '"time_descending"' in got[0]["post_data"]
    assert got[1]["verify"] == "102"
    assert got[1]["status"] == 461


def test_page_clear_responses_drops_pre_filter_batch() -> None:
    events = [
        {
            "method": "Network.requestWillBeSent",
            "params": {
                "requestId": "pre",
                "request": {"url": "https://edith.xiaohongshu.com/api/sns/web/v1/search/notes"},
            },
        },
        {
            "method": "Network.responseReceived",
            "params": {"requestId": "pre", "response": {"status": 200, "headers": {}}},
        },
        {"method": "Network.loadingFinished", "params": {"requestId": "pre"}},
    ]
    ws = _FakeWS(events, bodies={"pre": json.dumps({"code": 0, "data": {"items": [{"id": "1"}]}})})
    page = browser.Page(ws)  # type: ignore[arg-type]
    page.wait(0.05)
    page.clear_responses("/search/notes")
    assert page.responses("/search/notes", settle=0.0) == []


def test_page_clear_responses_marks_inflight_as_pre_cutoff() -> None:
    events = [
        {
            "method": "Network.requestWillBeSent",
            "params": {
                "requestId": "inflight",
                "request": {"url": "https://edith.xiaohongshu.com/api/sns/web/v1/search/notes"},
            },
        },
    ]
    ws = _FakeWS(
        events,
        bodies={"inflight": json.dumps({"code": 0, "data": {"items": [{"id": "old"}]}})},
    )
    page = browser.Page(ws)  # type: ignore[arg-type]
    page.clear_responses("/search/notes")
    # 筛选前发出的在途请求在 clear_responses 之后才返回
    ws._queue.extend(
        [
            json.dumps(
                {
                    "method": "Network.responseReceived",
                    "params": {"requestId": "inflight", "response": {"status": 200, "headers": {}}},
                }
            ),
            json.dumps({"method": "Network.loadingFinished", "params": {"requestId": "inflight"}}),
        ]
    )
    page.wait(0.05)
    got = page.responses("/search/notes", settle=0.0)
    assert len(got) == 1 and got[0]["pre_cutoff"] is True


def test_page_evaluate_raises_browser_error_on_exception() -> None:
    class _ErrWS(_FakeWS):
        def send(self, text: str) -> None:
            msg = json.loads(text)
            if msg.get("method") == "Runtime.evaluate":
                self._queue.insert(
                    0,
                    json.dumps(
                        {
                            "id": msg["id"],
                            "result": {
                                "exceptionDetails": {"exception": {"description": "ReferenceError"}}
                            },
                        }
                    ),
                )
            else:
                super().send(text)

    page = browser.Page(_ErrWS([]))  # type: ignore[arg-type]
    with pytest.raises(BrowserError, match="ReferenceError"):
        page.evaluate("broken()")


def test_page_redirect_reusing_request_id_preserves_pre_cutoff() -> None:
    events = [
        {
            "method": "Network.requestWillBeSent",
            "params": {
                "requestId": "redir1",
                "request": {"url": "https://edith.xiaohongshu.com/api/sns/web/v1/search/notes"},
            },
        },
    ]
    ws = _FakeWS(
        events,
        bodies={"redir1": json.dumps({"code": 0, "data": {"items": [{"id": "old"}]}})},
    )
    page = browser.Page(ws)  # type: ignore[arg-type]
    page.clear_responses("/search/notes")
    ws._queue.extend(
        [
            json.dumps(
                {
                    "method": "Network.requestWillBeSent",
                    "params": {
                        "requestId": "redir1",
                        "request": {
                            "url": "https://edith.xiaohongshu.com/api/sns/web/v1/search/notes?r=1"
                        },
                    },
                }
            ),
            json.dumps(
                {
                    "method": "Network.responseReceived",
                    "params": {"requestId": "redir1", "response": {"status": 200, "headers": {}}},
                }
            ),
            json.dumps({"method": "Network.loadingFinished", "params": {"requestId": "redir1"}}),
        ]
    )
    page.wait(0.05)
    got = page.responses("/search/notes", settle=0.0)
    assert len(got) == 1 and got[0]["pre_cutoff"] is True


def test_page_clear_responses_captures_late_461_during_get_response_body() -> None:
    """回归：clear_responses 在调 getResponseBody 期间若新到 461 风控响应，必须一并排空返回。"""
    late_events = [
        json.dumps(
            {
                "method": "Network.requestWillBeSent",
                "params": {
                    "requestId": "late461",
                    "request": {
                        "url": "https://edith.xiaohongshu.com/api/sns/web/v1/search/notes"
                    },
                },
            }
        ),
        json.dumps(
            {
                "method": "Network.responseReceived",
                "params": {
                    "requestId": "late461",
                    "response": {"status": 461, "headers": {}},
                },
            }
        ),
        json.dumps({"method": "Network.loadingFinished", "params": {"requestId": "late461"}}),
    ]

    class _InterleavedWS(_FakeWS):
        def send(self, text: str) -> None:
            msg = json.loads(text)
            if (
                msg.get("method") == "Network.getResponseBody"
                and (msg.get("params") or {}).get("requestId") == "first200"
            ):
                # 模拟在读取 first200 响应体前，CDP 先推送了一条新完成的 461 响应事件
                self._queue = late_events + self._queue
            super().send(text)

    initial_events = [
        {
            "method": "Network.requestWillBeSent",
            "params": {
                "requestId": "first200",
                "request": {"url": "https://edith.xiaohongshu.com/api/sns/web/v1/search/notes"},
            },
        },
        {
            "method": "Network.responseReceived",
            "params": {"requestId": "first200", "response": {"status": 200, "headers": {}}},
        },
        {"method": "Network.loadingFinished", "params": {"requestId": "first200"}},
    ]
    ws = _InterleavedWS(
        initial_events,
        bodies={
            "first200": json.dumps({"code": 0, "data": {"items": []}}),
            "late461": json.dumps({"code": 300012, "msg": "访问频繁"}),
        },
    )
    page = browser.Page(ws)  # type: ignore[arg-type]
    cleared = page.clear_responses("/search/notes")
    statuses = [r["status"] for r in cleared]
    assert 200 in statuses and 461 in statuses


def test_stop_cleans_process_group_after_leader_exits() -> None:
    import os
    import subprocess
    import sys
    import time

    from comment_section_cuecraft import runner

    if sys.platform == "win32":
        pytest.skip("POSIX 进程组清理回归")

    code = (
        "import subprocess, sys, time; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        "print(p.pid, flush=True)"
    )
    leader = runner.spawn([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    assert leader.stdout is not None
    child_pid_str = leader.stdout.readline().strip()
    leader.wait(timeout=5)
    assert leader.poll() is not None
    child_pid = int(child_pid_str)
    # 确认子进程在首领退出后仍存活
    os.kill(child_pid, 0)
    browser._stop(leader, None)
    # 给内核回收留短暂窗口
    for _ in range(20):
        try:
            os.kill(child_pid, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            break
    else:
        os.kill(child_pid, 9)
        pytest.fail("首领退出后 _stop() 未清理同进程组残留子进程")
