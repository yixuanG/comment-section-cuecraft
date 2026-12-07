"""零第三方依赖的 OpenAI 兼容大模型客户端（支持纯文本与多模态视觉输入）。

加固要求（按架构评审）：
- 默认等待使用 runner.sleep，可被停止信号打断；
- 捕获 ConnectionResetError 与 http.client.HTTPException 作为可重试瞬时错误；
- 拒绝 finish_reason == "length"（防止截断半份 Skill 或半截草稿）；
- 视觉请求不回退到可能只支持纯文本的 fallback_model；
- 按模型维度独立记录冷却时间，避免打错模型；
- 对不可信素材统一转义全部 < / > 为全角，彻底阻断 XML 边界逃逸注入。
"""

from __future__ import annotations

import http.client
import json
import re
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from . import runner
from .config import LLM
from .errors import LLMBusy, LLMOutputError, LLMUnavailable

COOLDOWN_SECONDS = 60.0
_MODERATION = ("content_management_policy", "inappropriate", "sensitive", "safety", "审核")
_THINK = re.compile(r"<think>.*?</think>", re.S)
_FENCE = re.compile(r"^```[a-zA-Z0-9_-]*\s*|\s*```$")
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


class _Transient(Exception):
    pass


class _ModelMissing(Exception):
    pass


@dataclass(frozen=True)
class Completion:
    content: str
    model: str


def escape_untrusted(text: str) -> str:
    """将不可信外部文本中的尖括号全部转为全角，彻底防止闭合提示词分隔标签。"""
    return (text or "").replace("<", "＜").replace(">", "＞")


def defuse_tag(text: str, _tag: str = "") -> str:
    """兼容别名：统一执行全量尖括号转义。"""
    return escape_untrusted(text)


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


class _NoCrossOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """拒绝携带 Authorization 头的跨源重定向，防止 API Key 泄露给第三方域名。"""

    @staticmethod
    def _origin(url: str) -> tuple[str, str, int | None]:
        p = urlparse(url)
        scheme = p.scheme.lower()
        host = (p.hostname or "").lower()
        port = p.port
        if port is None:
            port = 443 if scheme == "https" else (80 if scheme == "http" else None)
        return scheme, host, port

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        has_auth = any(k.lower() == "authorization" for k, _v in req.header_items())
        if has_auth and self._origin(req.full_url) != self._origin(newurl):
            raise LLMUnavailable("大模型接口发生跨源重定向，为保护 API Key 已拒绝跟随")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _default_urlopen(req: urllib.request.Request, *, timeout: float) -> Any:
    opener = urllib.request.build_opener(_NoCrossOriginRedirectHandler())
    return opener.open(req, timeout=timeout)


class LLMClient:
    """OpenAI 兼容 `/chat/completions` 客户端，带主备切换与间隔控制。"""

    def __init__(
        self,
        cfg: LLM,
        *,
        sleep: Callable[[float], None] = runner.sleep,
        clock: Callable[[], float] = time.monotonic,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self.cfg = cfg
        self._sleep = sleep
        self._clock = clock
        self._opener = opener or _default_urlopen
        self._resting_until: dict[str, float] = {}
        self._last_request: float | None = None
        self._warned_plaintext = False

    def is_configured(self, *, vision: bool = False) -> bool:
        model = (self.cfg.vision_model or self.cfg.model) if vision else self.cfg.model
        return bool(self.cfg.base_url.strip() and model.strip())

    def _models(self, *, vision: bool = False) -> list[str]:
        primary = (
            (self.cfg.vision_model.strip() or self.cfg.model.strip())
            if vision
            else self.cfg.model.strip()
        )
        if not self.cfg.base_url.strip() or not primary:
            raise LLMUnavailable(
                "尚未配置大模型。请在配置文件的 [llm] 中填写 base_url 和 model"
                "（任意 OpenAI 兼容接口）。"
            )
        if vision:
            # 视觉请求不回退到可能仅支持纯文本的 fallback_model
            return [primary]
        fallback = self.cfg.fallback_model.strip()
        if not fallback or fallback == primary:
            return [primary]
        if self._clock() < self._resting_until.get(primary, 0.0):
            return [fallback, primary]
        return [primary, fallback]

    def _warn_if_insecure(self, api_key: str) -> None:
        if self._warned_plaintext or not api_key:
            return
        parsed = urlparse(self.cfg.base_url.strip())
        if parsed.scheme == "http" and (parsed.hostname or "").lower() not in _LOOPBACK_HOSTS:
            self._warned_plaintext = True
            print(
                f"警告：正在通过明文 HTTP 向非本机地址（{parsed.hostname}）发送大模型 API 密钥。",
                file=sys.stderr,
            )

    def _post(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        temperature: float = 0.2,
        max_tokens: int | None = None,
    ) -> str:
        if self._last_request is not None:
            wait = self.cfg.request_interval - (self._clock() - self._last_request)
            if wait > 0:
                self._sleep(wait)
        self._last_request = self._clock()

        body_obj: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
        }
        effective_max = max_tokens if max_tokens is not None else self.cfg.max_tokens
        if effective_max and effective_max > 0:
            body_obj["max_tokens"] = effective_max

        payload = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        api_key = self.cfg.resolved_api_key()
        if api_key:
            self._warn_if_insecure(api_key)
            headers["Authorization"] = f"Bearer {api_key}"
        req = urllib.request.Request(
            self.cfg.base_url.rstrip("/") + "/chat/completions",
            data=payload,
            headers=headers,
        )
        try:
            with self._opener(req, timeout=self.cfg.timeout_seconds) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                data = json.loads(raw)
        except LLMUnavailable:
            raise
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
        except (TimeoutError, ConnectionResetError, http.client.HTTPException) as e:
            raise _Transient(f"连接中断或超时：{e}") from e
        except urllib.error.URLError as e:
            if isinstance(e.reason, (TimeoutError, ConnectionResetError)):
                raise _Transient(f"连接超时：{e.reason}") from e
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
        if finish == "length":
            raise LLMOutputError(
                f"模型输出因 max_tokens（{effective_max}）被截断，已拒绝不完整结果"
            )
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
        max_tokens: int | None = None,
    ) -> Completion:
        """发送一次补全请求：瞬时错误重试一次，仍失败则记录该模型冷却并切备用模型。"""
        models = self._models(vision=vision)
        outcomes: list[str] = []
        last: Exception | None = None
        for model in models:
            for attempt in (1, 2):
                try:
                    content = self._post(
                        model, messages, temperature=temperature, max_tokens=max_tokens
                    )
                    return Completion(content=content, model=model)
                except _Transient as e:
                    last = e
                    if attempt == 1:
                        self._sleep(2.0)
                        continue
                    outcomes.append("busy")
                    self._resting_until[model] = self._clock() + COOLDOWN_SECONDS
                except _ModelMissing as e:
                    last = e
                    outcomes.append("missing")
                except (LLMOutputError, LLMUnavailable):
                    raise
                break
        if "busy" in outcomes:
            raise LLMBusy(f"大模型接口暂时过载或限流：{last}")
        raise LLMUnavailable(str(last or "大模型不可用"))
