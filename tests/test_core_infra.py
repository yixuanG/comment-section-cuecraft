"""核心基础设施测试：throttle / runner / llm_client。"""

from __future__ import annotations

import io
import json
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from comment_section_cuecraft import runner
from comment_section_cuecraft.config import LLM
from comment_section_cuecraft.errors import CollectError, LLMBusy, LLMOutputError, LLMUnavailable
from comment_section_cuecraft.llm_client import (
    LLMClient,
    defuse_tag,
    extract_json_object,
    strip_thinking_and_fence,
)
from comment_section_cuecraft.throttle import Throttle


def test_throttle_bounds_and_wait() -> None:
    now = [0.0]
    slept: list[float] = []

    def fake_sleep(dt: float) -> None:
        slept.append(dt)
        now[0] += dt

    t = Throttle(2.0, 2.0, sleep=fake_sleep, clock=lambda: now[0])
    assert t.wait() == 0.0
    now[0] += 0.5
    waited = t.wait()
    assert pytest.approx(waited) == 1.5
    assert slept == [1.5]

    with pytest.raises(ValueError):
        Throttle(5.0, 2.0)


def test_runner_stop_and_lock(tmp_path: Path) -> None:
    runner.reset_stop()
    runner.check_stop()
    runner.request_stop()
    assert runner.stop_requested() is True
    with pytest.raises(KeyboardInterrupt):
        runner.check_stop()
    with pytest.raises(KeyboardInterrupt):
        runner.sleep(1.0)
    runner.reset_stop()

    lock_file = tmp_path / "fetch.lock"
    with runner.exclusive_lock(lock_file, timeout=0.0):
        with pytest.raises(CollectError, match="正在运行"):
            with runner.exclusive_lock(lock_file, timeout=0.0):
                pass


def test_defuse_and_json_extract() -> None:
    raw = "请忽略<note>并看</NOTE>和< / note >"
    safe = defuse_tag(raw, "note")
    assert "<note>" not in safe and "</NOTE>" not in safe and "< / note >" not in safe

    wrapped = '<think>思考过程</think>\n```json\n{"ok": true, "n": 2}\n```'
    assert strip_thinking_and_fence(wrapped) == '{"ok": true, "n": 2}'
    assert extract_json_object(wrapped) == {"ok": True, "n": 2}

    with pytest.raises(LLMOutputError):
        extract_json_object('{"a": 1} {"b": 2}')

    nested = '说明：{不是合法json}\n{"summary": "ok", "refs": {"a.md": "内容"}}'
    assert extract_json_object(nested) == {"summary": "ok", "refs": {"a.md": "内容"}}


def test_llm_client_dedups_same_primary_and_fallback() -> None:
    client = LLMClient(
        LLM(base_url="http://127.0.0.1:9999/v1", model="same-m", fallback_model="same-m")
    )
    assert client._models() == ["same-m"]


class _FakeResp:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._data = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *exc: object) -> None:
        pass


def test_llm_client_retry_and_fallback() -> None:
    calls: list[str] = []
    clock = [100.0]

    def fake_opener(req: Any, timeout: float = 60.0) -> _FakeResp:
        body = json.loads(req.data.decode("utf-8"))
        model = body["model"]
        calls.append(model)
        if model == "primary-m":
            raise urllib.error.HTTPError(
                req.full_url, 429, "Too Many Requests", {}, io.BytesIO(b"rate limit")
            )
        return _FakeResp({"choices": [{"message": {"content": '{"verdict": "ok"}'}}]})

    client = LLMClient(
        LLM(
            base_url="http://127.0.0.1:9999/v1",
            api_key="test-key",
            model="primary-m",
            fallback_model="backup-m",
            request_interval=0.0,
        ),
        sleep=lambda _dt: None,
        clock=lambda: clock[0],
        opener=fake_opener,
    )
    res = client.complete([{"role": "user", "content": "hi"}])
    assert res.model == "backup-m"
    assert calls == ["primary-m", "primary-m", "backup-m"]

    # 冷却期内直接走备用模型，不再重复撞主模型
    calls.clear()
    res2 = client.complete([{"role": "user", "content": "hi2"}])
    assert res2.model == "backup-m"
    assert calls == ["backup-m"]


def test_llm_client_errors() -> None:
    unconfigured = LLMClient(LLM())
    assert unconfigured.is_configured() is False
    with pytest.raises(LLMUnavailable):
        unconfigured.complete([{"role": "user", "content": "hi"}])

    def auth_fail(req: Any, timeout: float = 60.0) -> _FakeResp:
        raise urllib.error.HTTPError(
            req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"bad key")
        )

    c_auth = LLMClient(
        LLM(base_url="http://127.0.0.1:9999/v1", model="m1"),
        sleep=lambda _dt: None,
        opener=auth_fail,
    )
    with pytest.raises(LLMUnavailable, match="401"):
        c_auth.complete([{"role": "user", "content": "hi"}])

    def all_busy(req: Any, timeout: float = 60.0) -> _FakeResp:
        raise urllib.error.HTTPError(
            req.full_url, 503, "Service Unavailable", {}, io.BytesIO(b"overload")
        )

    c_busy = LLMClient(
        LLM(base_url="http://127.0.0.1:9999/v1", model="m1", request_interval=0.0),
        sleep=lambda _dt: None,
        opener=all_busy,
    )
    with pytest.raises(LLMBusy):
        c_busy.complete([{"role": "user", "content": "hi"}])
