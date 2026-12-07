"""零第三方依赖的 OpenAI 兼容大模型客户端（支持纯文本与多模态视觉输入）。

统一供以下模块使用：
- vision.py：识别小红书首图与配图中的文字
- triage.py：可选的求助意向判定
- distill.py：旁观样本 / 修改 Diff 提炼为 SKILL.md 草案
- drafter.py：阶段 2 按 SKILL.md 起草回复
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .config import LLM
from .errors import LLMBusy, LLMOutputError, LLMUnavailable

COOLDOWN_SECONDS = 60.0
_MODERATION = ("content_management_policy", "inappropriate", "sensitive", "safety", "审核")
_THINK = re.compile(r"<think>.*?</think>", re.S)
_FENCE = re.compile(r"^```[a-zA-Z0-9_-]*\s*|\s*```$")


class _Transient(Exception):
    pass


class _ModelMissing(Exception):
    pass


@dataclass(frozen=True)
class Completion:
    content: str
    model: str


def defuse_tag(text: str, tag: str) -> str:
    """拆掉不可信素材里可能冒充边界分隔符的 XML 标签，防提示词注入。"""
    pat = re.compile(rf"<\s*(/?)\s*{re.escape(tag)}\s*>", re.I)
    return pat.sub(lambda m: f"＜{m.group(1)}{tag}＞", text or "")


def strip_thinking_and_fence(content: str) -> str:
    text = _THINK.sub("", content or "").strip()
    return _FENCE.sub("", text).strip()


def extract_json_object(content: str) -> dict[str, Any]:
    """从模型回复中提取唯一最外层 JSON 对象，容忍思考标签与代码块包裹。"""
    text = strip_thinking_and_fence(content)
    decoder = json.JSONDecoder()
    pos = 0
    found: list[dict[str, Any]] = []
    while True:
        idx = text.find("{", pos)
        if idx == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, idx)
        except json.JSONDecodeError:
            pos = idx + 1
            continue
        if isinstance(obj, dict):
            found.append(obj)
        pos = end
    if len(found) != 1:
        raise LLMOutputError(f"期望返回 1 个 JSON 对象，实际解析到 {len(found)} 个")
    return found[0]


class LLMClient:
    """OpenAI 兼容 `/chat/completions` 客户端，带主备切换与间隔控制。"""

    def __init__(
        self,
        cfg: LLM,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self.cfg = cfg
        self._sleep = sleep
        self._clock = clock
        self._opener = opener or urllib.request.urlopen
        self._primary_resting_until = 0.0
        self._last_request: float | None = None

    def is_configured(self, *, vision: bool = False) -> bool:
        model = (self.cfg.vision_model or self.cfg.model) if vision else self.cfg.model
        return bool(self.cfg.base_url.strip() and model.strip())

    def _models(self, *, vision: bool = False) -> list[str]:
        primary = (
            (self.cfg.vision_model.strip() or self.cfg.model.strip())
            if vision
            else self.cfg.model.strip()
        )
        fallback = self.cfg.fallback_model.strip()
        if not self.cfg.base_url.strip() or not primary:
            raise LLMUnavailable(
                "尚未配置大模型。请在配置文件的 [llm] 中填写 base_url 和 model"
                "（任意 OpenAI 兼容接口）。"
            )
        if fallback and fallback != primary and self._clock() < self._primary_resting_until:
            return [fallback, primary]
        return [m for m in (primary, fallback) if m and (m == primary or m != primary)]

    def _post(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        temperature: float = 0.2,
    ) -> str:
        if self._last_request is not None:
            wait = self.cfg.request_interval - (self._clock() - self._last_request)
            if wait > 0:
                self._sleep(wait)
        self._last_request = self._clock()

        payload = json.dumps(
            {"model": model, "messages": messages, "temperature": temperature},
            ensure_ascii=False,
        ).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.cfg.api_key:
            headers["Authorization"] = f"Bearer {self.cfg.api_key}"
        req = urllib.request.Request(
            self.cfg.base_url.rstrip("/") + "/chat/completions",
            data=payload,
            headers=headers,
        )
        try:
            with self._opener(req, timeout=self.cfg.timeout_seconds) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                data = json.loads(raw)
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", errors="replace")[:500]
            low = text.lower()
            if e.code in (401, 403):
                raise LLMUnavailable(f"大模型接口拒绝访问（HTTP {e.code}），请检查 api_key") from e
            if e.code in (429, 500, 502, 503, 504):
                raise _Transient(f"HTTP {e.code} {text[:120]}") from e
            if e.code in (400, 404) and "model" in low and "not found" in low:
                raise _ModelMissing(f"模型 {model} 不存在：{text[:120]}") from e
            if any(w in low for w in _MODERATION):
                raise LLMOutputError(f"内容被接口拒绝：{text[:120]}") from e
            raise LLMOutputError(f"HTTP {e.code} {text[:120]}") from e
        except TimeoutError as e:
            raise _Transient("超时") from e
        except urllib.error.URLError as e:
            if isinstance(e.reason, TimeoutError):
                raise _Transient("超时") from e
            raise LLMUnavailable(f"连不上大模型接口 {self.cfg.base_url}：{e.reason}") from e
        except json.JSONDecodeError as e:
            raise LLMOutputError("接口返回的不是合法 JSON") from e

        try:
            choice = data["choices"][0]
            content = choice["message"].get("content")
        except (KeyError, IndexError, TypeError, AttributeError) as e:
            raise LLMOutputError("接口返回结构异常") from e

        finish = choice.get("finish_reason")
        if finish == "content_filter":
            raise LLMOutputError("内容被模型安全策略拒绝")
        if isinstance(content, list):
            parts = [str(p.get("text") or "") for p in content if isinstance(p, dict)]
            content = "\n".join(p for p in parts if p).strip()
        if not isinstance(content, str) or not content.strip():
            raise LLMOutputError(f"模型返回空内容（finish_reason={finish}）")
        return content

    def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        vision: bool = False,
        temperature: float = 0.2,
    ) -> Completion:
        """发送一次补全请求：瞬时错误重试一次，仍失败则切备用模型。"""
        models = self._models(vision=vision)
        primary = models[0]
        outcomes: list[str] = []
        last: Exception | None = None
        for model in models:
            for attempt in (1, 2):
                try:
                    content = self._post(model, messages, temperature=temperature)
                    return Completion(content=content, model=model)
                except _Transient as e:
                    last = e
                    if attempt == 1:
                        self._sleep(2.0)
                        continue
                    outcomes.append("busy")
                    if model == primary:
                        self._primary_resting_until = self._clock() + COOLDOWN_SECONDS
                except _ModelMissing as e:
                    last = e
                    outcomes.append("missing")
                except LLMOutputError:
                    raise
                break
        if "busy" in outcomes:
            raise LLMBusy(f"大模型接口暂时过载或限流：{last}")
        raise LLMUnavailable(str(last or "大模型不可用"))
