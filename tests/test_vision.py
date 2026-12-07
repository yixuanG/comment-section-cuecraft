"""Slice 2 离线单元测试：安全图片下载缓存（SSRF/重定向/体积限额/魔数校验）与 ImageTextReader。"""

from __future__ import annotations

import hashlib
import io
import json
import socket
import threading
import time
import urllib.request
import urllib.response
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from comment_section_cuecraft import db, vision
from comment_section_cuecraft.config import LLM, OCR, Config, Images
from comment_section_cuecraft.errors import LLMOutputError, ToolMissing
from comment_section_cuecraft.llm_client import LLMClient
from comment_section_cuecraft.models import Cue, CueImage
from comment_section_cuecraft.vision import (
    CHUNK_SIZE,
    LocalOCRReader,
    NullImageTextReader,
    VisionLLMReader,
    _PinnedHTTPSConnection,
    build_image_reader,
    cache_cue_images,
    detect_image_magic,
    download_image,
    run_ocr_for_cue,
    safe_image_dir,
)

ALLOWED_HOSTS = ("*.xhscdn.com", "*.xiaohongshu.com", "img.exact-allow.test")

JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00payload"
PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01payload"
WEBP_BYTES = b"RIFF\x24\x00\x00\x00WEBPVP8 \x18\x00\x00\x00payload12345"
GIF87_BYTES = b"GIF87a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff\x00\x00\x00,"
GIF89_BYTES = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff\x00\x00\x00;"
HEIF_BYTES = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic"
HTML_BYTES = b"<!DOCTYPE html><html><body>not an image</body></html>"
SVG_BYTES = b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"></svg>'


def _make_headers(extra: dict[str, str] | None = None) -> Message:
    msg = Message()
    for k, v in (extra or {}).items():
        msg[k] = v
    return msg


class _MockRouteHandler(urllib.request.BaseHandler):
    """纯内存离线 HTTP/HTTPS 处理器，用于端到端驱动 urllib 重定向链而不发起任何真实网络请求。"""

    def __init__(
        self,
        routes: dict[str, tuple[int, dict[str, str], bytes]],
    ) -> None:
        self.routes = routes
        self.seen_requests: list[tuple[str, dict[str, str]]] = []

    def _handle(self, req: urllib.request.Request) -> Any:
        hdrs = {k.lower(): v for k, v in req.header_items()}
        self.seen_requests.append((req.full_url, hdrs))
        status, resp_headers, body = self.routes.get(
            req.full_url, (404, {}, b"not found")
        )
        fp = io.BytesIO(body)
        resp = urllib.response.addinfourl(
            fp, _make_headers(resp_headers), req.full_url, status
        )
        resp.msg = "OK"
        return resp

    def https_open(self, req: urllib.request.Request) -> Any:
        return self._handle(req)

    def http_open(self, req: urllib.request.Request) -> Any:
        return self._handle(req)


class _StreamingBombResp:
    """模拟超大流式响应，用于验证超过 max_bytes 时立刻中断而不会读完全部数据。"""

    def __init__(self, header: bytes, chunk_count: int, chunk_size: int = CHUNK_SIZE) -> None:
        self._header = header
        self._remaining_chunks = chunk_count
        self._chunk_size = chunk_size
        self.chunks_read = 0
        self.closed = False

    def geturl(self) -> str:
        return "https://sns-webpic-qc.xhscdn.com/huge.jpg"

    def read(self, amt: int = CHUNK_SIZE) -> bytes:
        if self._header:
            out = self._header[:amt]
            self._header = self._header[amt:]
            self.chunks_read += 1
            return out
        if self._remaining_chunks <= 0:
            return b""
        self._remaining_chunks -= 1
        self.chunks_read += 1
        return b"x" * min(amt, self._chunk_size)

    def __enter__(self) -> _StreamingBombResp:
        return self

    def __exit__(self, *exc: object) -> None:
        self.closed = True


def _make_cfg(tmp_path: Path, *, ocr_backend: str = "local", max_per_note: int = 3) -> Config:
    return Config(
        data_dir=tmp_path / "data",
        skills_dir=tmp_path / "skills",
        images=Images(
            max_per_note=max_per_note,
            max_bytes=5 * 1024 * 1024,
            allowed_hosts=ALLOWED_HOSTS,
        ),
        ocr=OCR(backend=ocr_backend),
        llm=LLM(
            base_url="http://127.0.0.1:9999/v1",
            api_key="test-local",
            model="text-m",
            vision_model="vl-m",
            request_interval=0.0,
        ),
    )


def test_safe_image_dir_validation(tmp_path: Path) -> None:
    images_dir = tmp_path / "images"
    ok = safe_image_dir(images_dir, "xiaohongshu", "690000000000000000000001")
    assert ok == images_dir / "xiaohongshu" / "690000000000000000000001"

    with pytest.raises(ValueError, match="平台"):
        safe_image_dir(images_dir, "unknown_plat", "690000000000000000000001")

    for bad_id in ("", "../escape", "a/b", "note..1", "bad space", "a" * 65):
        with pytest.raises(ValueError, match="note_id"):
            safe_image_dir(images_dir, "xiaohongshu", bad_id)


def test_download_image_ssrf_and_redirect_guards(tmp_path: Path) -> None:
    dest = tmp_path / "dest"

    # 1. 非 https 协议全部拒绝
    for bad_url in (
        "http://sns-webpic-qc.xhscdn.com/a.jpg",
        "file:///etc/passwd",
        "ftp://sns-webpic-qc.xhscdn.com/a.jpg",
    ):
        with pytest.raises(ValueError, match="https"):
            download_image(
                bad_url, dest, 0, allowed_hosts=ALLOWED_HOSTS, max_bytes=1024 * 1024
            )

    # 2. 非白名单域名、伪造后缀域名、裸根域名（未精确放行）、IP 字面量、URL 凭据一律拒绝
    for bad_host_url in (
        "https://evil.example.com/a.jpg",
        "https://evilxhscdn.com/a.jpg",
        "https://xhscdn.com/a.jpg",
        "https://127.0.0.1/a.jpg",
        "https://169.254.169.254/latest/meta-data/",
        "https://[::1]/a.jpg",
        "https://user:pass@sns-webpic-qc.xhscdn.com/a.jpg",
    ):
        with pytest.raises(ValueError):
            download_image(
                bad_host_url,
                dest,
                0,
                allowed_hosts=(*ALLOWED_HOSTS, "127.0.0.1"),
                max_bytes=1024 * 1024,
            )

    # 3. 开放重定向跳内网 IP -> 立即拦截，绝不请求内网目标
    ssrf_handler = _MockRouteHandler(
        {
            "https://sns-webpic-qc.xhscdn.com/hop-ip": (
                302,
                {"Location": "https://169.254.169.254/latest/meta-data"},
                b"",
            ),
            "https://169.254.169.254/latest/meta-data": (200, {}, JPEG_BYTES),
        }
    )
    with pytest.raises(ValueError, match="IP"):
        download_image(
            "https://sns-webpic-qc.xhscdn.com/hop-ip",
            dest,
            0,
            allowed_hosts=ALLOWED_HOSTS,
            max_bytes=1024 * 1024,
            opener=ssrf_handler,
        )
    assert [u for u, _ in ssrf_handler.seen_requests] == [
        "https://sns-webpic-qc.xhscdn.com/hop-ip"
    ]

    # 4. 开放重定向跳非白名单外站或降级为 http:// -> 立即拦截
    downgrade_handler = _MockRouteHandler(
        {
            "https://sns-webpic-qc.xhscdn.com/hop-http": (
                301,
                {"Location": "http://sns-webpic-qc.xhscdn.com/plain.jpg"},
                b"",
            ),
            "https://sns-webpic-qc.xhscdn.com/hop-evil": (
                302,
                {"Location": "https://attacker.invalid/p.jpg"},
                b"",
            ),
        }
    )
    with pytest.raises(ValueError, match="https"):
        download_image(
            "https://sns-webpic-qc.xhscdn.com/hop-http",
            dest,
            0,
            allowed_hosts=ALLOWED_HOSTS,
            max_bytes=1024 * 1024,
            opener=downgrade_handler,
        )
    with pytest.raises(ValueError, match="白名单"):
        download_image(
            "https://sns-webpic-qc.xhscdn.com/hop-evil",
            dest,
            0,
            allowed_hosts=ALLOWED_HOSTS,
            max_bytes=1024 * 1024,
            opener=downgrade_handler,
        )

    # 5. 超过 3 跳重定向（第 4 跳）-> 立即拦截
    loop_handler = _MockRouteHandler(
        {
            "https://sns-webpic-qc.xhscdn.com/r0": (
                302,
                {"Location": "https://sns-webpic-qc.xhscdn.com/r1"},
                b"",
            ),
            "https://sns-webpic-qc.xhscdn.com/r1": (
                302,
                {"Location": "https://sns-webpic-qc.xhscdn.com/r2"},
                b"",
            ),
            "https://sns-webpic-qc.xhscdn.com/r2": (
                302,
                {"Location": "https://sns-webpic-qc.xhscdn.com/r3"},
                b"",
            ),
            "https://sns-webpic-qc.xhscdn.com/r3": (
                302,
                {"Location": "https://sns-webpic-qc.xhscdn.com/r4"},
                b"",
            ),
            "https://sns-webpic-qc.xhscdn.com/r4": (200, {}, JPEG_BYTES),
        }
    )
    with pytest.raises(ValueError, match="重定向次数超过上限"):
        download_image(
            "https://sns-webpic-qc.xhscdn.com/r0",
            dest,
            0,
            allowed_hosts=ALLOWED_HOSTS,
            max_bytes=1024 * 1024,
            opener=loop_handler,
        )

    # 6. 白名单内合法 2 跳重定向（含 Set-Cookie 也不得在下一跳回传 Cookie）
    valid_redirect_handler = _MockRouteHandler(
        {
            "https://sns-webpic-qc.xhscdn.com/start": (
                302,
                {
                    "Location": "https://img.exact-allow.test/final.bin",
                    "Set-Cookie": "track_id=should_never_be_sent",
                },
                b"",
            ),
            "https://img.exact-allow.test/final.bin": (200, {}, WEBP_BYTES),
        }
    )
    dl = download_image(
        "https://sns-webpic-qc.xhscdn.com/start",
        dest,
        0,
        allowed_hosts=ALLOWED_HOSTS,
        max_bytes=1024 * 1024,
        opener=valid_redirect_handler,
    )
    assert dl.ext == ".webp" and dl.mime == "image/webp"
    assert dl.path == dest / "0.webp" and dl.path.read_bytes() == WEBP_BYTES
    assert len(valid_redirect_handler.seen_requests) == 2
    for _url, hdrs in valid_redirect_handler.seen_requests:
        assert "cookie" not in hdrs
        assert hdrs.get("referer") == "https://www.xiaohongshu.com/"
        assert "mozilla" in hdrs.get("user-agent", "").lower()


def test_download_image_5mb_size_limit_aborts_immediately(tmp_path: Path) -> None:
    dest = tmp_path / "oversize"
    max_bytes = 5 * 1024 * 1024  # 5MB
    # 共准备 200 个 64KB chunk（约 12.5MB），超过 5MB（80 个 chunk）时必须立刻中断
    bomb = _StreamingBombResp(header=JPEG_BYTES, chunk_count=200, chunk_size=CHUNK_SIZE)

    with pytest.raises(ValueError, match="超过上限"):
        download_image(
            "https://sns-webpic-qc.xhscdn.com/huge.jpg",
            dest,
            0,
            allowed_hosts=ALLOWED_HOSTS,
            max_bytes=max_bytes,
            opener=lambda _req, timeout=20.0: bomb,
        )

    assert bomb.closed is True
    # 5MB / 64KB = 80 个 chunk，加上首块 header，最多读到 82 次即中断，绝不会把 200 块读完
    assert bomb.chunks_read <= 83
    if dest.exists():
        assert list(dest.iterdir()) == []


def test_magic_bytes_accepts_four_formats_and_rejects_heif_html_svg(tmp_path: Path) -> None:
    dest = tmp_path / "magic"
    valid_cases = [
        ("https://sns-webpic-qc.xhscdn.com/fake.html", JPEG_BYTES, 0, ".jpg", "image/jpeg"),
        ("https://sns-webpic-qc.xhscdn.com/noext", PNG_BYTES, 1, ".png", "image/png"),
        ("https://sns-webpic-qc.xhscdn.com/pic.jpg", WEBP_BYTES, 2, ".webp", "image/webp"),
        ("https://sns-webpic-qc.xhscdn.com/a.bin", GIF87_BYTES, 3, ".gif", "image/gif"),
        ("https://sns-webpic-qc.xhscdn.com/b.bin", GIF89_BYTES, 4, ".gif", "image/gif"),
    ]
    routes = {
        url: (200, {"Content-Type": "text/html"}, payload)
        for url, payload, *_ in valid_cases
    }
    handler = _MockRouteHandler(routes)

    for url, payload, idx, expected_ext, expected_mime in valid_cases:
        dl = download_image(
            url,
            dest,
            idx,
            allowed_hosts=ALLOWED_HOSTS,
            max_bytes=1024 * 1024,
            opener=handler,
        )
        assert dl.ext == expected_ext
        assert dl.mime == expected_mime
        assert dl.bytes_size == len(payload)
        assert dl.sha256 == hashlib.sha256(payload).hexdigest()
        assert dl.path == dest / f"{idx}{expected_ext}"
        assert dl.path.read_bytes() == payload

    for bad_bytes in (HEIF_BYTES, HTML_BYTES, SVG_BYTES, b"BM12345678901234"):
        with pytest.raises(ValueError, match="魔数"):
            detect_image_magic(bad_bytes)

    bad_handler = _MockRouteHandler(
        {
            "https://sns-webpic-qc.xhscdn.com/p.heic": (
                200,
                {"Content-Type": "image/jpeg"},
                HEIF_BYTES,
            ),
            "https://sns-webpic-qc.xhscdn.com/p.html": (
                200,
                {"Content-Type": "image/png"},
                HTML_BYTES,
            ),
        }
    )
    for bad_url in (
        "https://sns-webpic-qc.xhscdn.com/p.heic",
        "https://sns-webpic-qc.xhscdn.com/p.html",
    ):
        with pytest.raises(ValueError, match="魔数"):
            download_image(
                bad_url,
                dest,
                9,
                allowed_hosts=ALLOWED_HOSTS,
                max_bytes=1024 * 1024,
                opener=bad_handler,
            )
    assert not (dest / "9.jpg").exists() and not (dest / "9.png").exists()


def test_cache_cue_images_and_readers_and_vision_length_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_cfg(tmp_path, ocr_backend="none", max_per_note=2)
    conn = db.connect(cfg.db_path)
    try:
        db.init(conn)
        note_id = "690000000000000000000099"
        db.upsert_cue(
            conn,
            Cue(
                platform="xiaohongshu",
                note_id=note_id,
                url=f"https://www.xiaohongshu.com/explore/{note_id}",
                note_type="image",
                title="读图测试",
            ),
        )

        handler = _MockRouteHandler(
            {
                "https://sns-webpic-qc.xhscdn.com/0.webp": (200, {}, WEBP_BYTES),
                "https://sns-webpic-qc.xhscdn.com/1.bad": (200, {}, HTML_BYTES),
                "https://sns-webpic-qc.xhscdn.com/2.png": (200, {}, PNG_BYTES),
            }
        )
        # 输入 3 张但 max_per_note=2：最多处理前 2 张；第 1 张成功、第 2 张魔数失败但不崩溃整帖
        imgs = [
            CueImage(idx=0, url="https://sns-webpic-qc.xhscdn.com/0.webp"),
            CueImage(idx=1, url="https://sns-webpic-qc.xhscdn.com/1.bad"),
            CueImage(idx=2, url="https://sns-webpic-qc.xhscdn.com/2.png"),
        ]
        cached = cache_cue_images(
            conn, cfg, "xiaohongshu", note_id, imgs, opener=handler
        )
        assert len(cached) == 2
        assert cached[0].fetch_status == "ok"
        assert cached[0].local_relpath == f"xiaohongshu/{note_id}/0.webp"
        assert cached[1].fetch_status == "failed" and "魔数" in cached[1].fetch_error

        # 再补一张 idx=2 成功图片用于多图对齐 OCR 测试
        cfg3 = _make_cfg(tmp_path, ocr_backend="local", max_per_note=3)
        cache_cue_images(conn, cfg3, "xiaohongshu", note_id, [imgs[2]], opener=handler)

        # 1) LocalOCRReader 无可用本机引擎时抛清晰的 ToolMissing
        monkeypatch.setattr("comment_section_cuecraft.vision._detect_local_ocr", lambda: None)
        missing_reader = build_image_reader(cfg3)
        assert isinstance(missing_reader, LocalOCRReader)
        with pytest.raises(ToolMissing, match="ocr.backend"):
            run_ocr_for_cue(conn, cfg3, "xiaohongshu", note_id, reader=missing_reader)

        # 2) LocalOCRReader 注入 ocr_fn 正常按序回写 fetch_status='ok' 的 idx=0 和 idx=2
        local_reader = LocalOCRReader(
            ocr_fn=lambda p: f"本地识别:{p.name}", model_name="mock-local"
        )
        count = run_ocr_for_cue(conn, cfg3, "xiaohongshu", note_id, reader=local_reader)
        assert count == 2
        rows = conn.execute(
            "SELECT idx, fetch_status, ocr_text, ocr_backend, ocr_model, ocr_status "
            "FROM cue_images WHERE note_id=? ORDER BY idx ASC",
            (note_id,),
        ).fetchall()
        assert rows[0]["ocr_text"] == "本地识别:0.webp"
        assert rows[0]["ocr_backend"] == "local" and rows[0]["ocr_status"] == "ok"
        assert rows[1]["fetch_status"] == "failed" and rows[1]["ocr_status"] == "pending"
        assert rows[2]["ocr_text"] == "本地识别:2.png"
        # 已是 ocr_status='ok' 的图片再次调用不会重复识别
        assert run_ocr_for_cue(conn, cfg3, "xiaohongshu", note_id, reader=local_reader) == 0

        # 3) NullImageTextReader 返回等长空串
        null_reader = build_image_reader(_make_cfg(tmp_path, ocr_backend="none"))
        assert isinstance(null_reader, NullImageTextReader)
        assert null_reader.read([Path("a"), Path("b")]) == ["", ""]

        # 4) VisionLLMReader：校验 base64、不要求 summary 字段、长度不对齐必抛 LLMOutputError
        p0 = cfg.images_dir / f"xiaohongshu/{note_id}/0.webp"
        p2 = cfg.images_dir / f"xiaohongshu/{note_id}/2.png"
        captured_bodies: list[dict[str, Any]] = []
        responses = [
            # 第一次故意只返回 1 条（输入 2 张图）-> 必须抛 LLMOutputError
            {"choices": [{"message": {"content": '{"texts": ["只有一张"]}'}}]},
            # 第二次正常返回等长 2 条
            {"choices": [{"message": {"content": '{"texts": ["封面课程A", "内页课表B"]}'}}]},
        ]

        class _FakeLLMResp:
            def __init__(self, obj: dict[str, Any]) -> None:
                self._raw = json.dumps(obj).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self) -> _FakeLLMResp:
                return self

            def __exit__(self, *exc: object) -> None:
                pass

        def fake_llm_opener(req: Any, timeout: float = 60.0) -> _FakeLLMResp:
            captured_bodies.append(json.loads(req.data.decode("utf-8")))
            return _FakeLLMResp(responses.pop(0))

        llm_client = LLMClient(cfg3.llm, sleep=lambda _s: None, opener=fake_llm_opener)
        vision_reader = VisionLLMReader(llm_client)

        with pytest.raises(LLMOutputError, match="不对齐"):
            vision_reader.read([p0, p2])

        aligned = vision_reader.read([p0, p2])
        assert aligned == ["封面课程A", "内页课表B"]
        assert vision_reader.last_model == "vl-m"

        sent_msg = captured_bodies[-1]["messages"]
        user_parts = sent_msg[1]["content"]
        assert "不要输出 summary" in user_parts[0]["text"]
        assert user_parts[1]["image_url"]["url"].startswith("data:image/webp;base64,")
        assert user_parts[2]["image_url"]["url"].startswith("data:image/png;base64,")
    finally:
        conn.close()


@pytest.mark.parametrize(
    "resolved_infos",
    [
        [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))],
        [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 443))],
        [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))],
        [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 443, 0, 0))],
        [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:127.0.0.1", 443, 0, 0))],
        [
            # 混合公网 + 内网轮询结果也必须整体拒绝，零连接尝试
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
        ],
    ],
)
def test_download_image_rejects_non_public_dns_resolutions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    resolved_infos: list[tuple[Any, ...]],
) -> None:
    connect_calls: list[Any] = []

    def _forbid_connect(self: _PinnedHTTPSConnection) -> None:
        connect_calls.append(self._sockaddr)
        raise AssertionError("非公网 DNS 解析绝不允许发起底层连接")

    monkeypatch.setattr(vision.socket, "getaddrinfo", lambda *a, **kw: resolved_infos)
    monkeypatch.setattr(_PinnedHTTPSConnection, "connect", _forbid_connect)

    with pytest.raises(ValueError, match="非公网"):
        download_image(
            "https://sns-webpic-qc.xhscdn.com/test.jpg",
            tmp_path / "dns_block",
            0,
            allowed_hosts=ALLOWED_HOSTS,
            max_bytes=1024 * 1024,
        )
    assert connect_calls == []


def test_download_image_ignores_proxy_env_skips_redirect_body_preserves_sni_and_enforces_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. 故意配置不可达的代理环境变量，验证下载器完全忽略 HTTP_PROXY / HTTPS_PROXY / ALL_PROXY
    for env_key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(env_key, "http://127.0.0.1:1")

    dns_map = {
        "sns-webpic-qc.xhscdn.com": [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        ],
        "img.exact-allow.test": [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.35", 443))
        ],
    }

    def _fake_getaddrinfo(host: str, port: int, *args: Any, **kwargs: Any) -> list[Any]:
        if host not in dns_map:
            raise AssertionError(f"意外的 DNS 查询（疑似触碰代理）：{host}:{port}")
        return dns_map[host]

    monkeypatch.setattr(vision.socket, "getaddrinfo", _fake_getaddrinfo)

    recorded_connections: list[tuple[str, str]] = []
    redirect_body_sent = 0
    server_threads: list[threading.Thread] = []

    def _attach_wire_server(
        self: _PinnedHTTPSConnection,
        responder: Any,
    ) -> None:
        recorded_connections.append((self._connect_ip, self._server_hostname))
        client_sock, server_sock = socket.socketpair()
        if isinstance(self.timeout, (int, float)):
            client_sock.settimeout(float(self.timeout))
        # 验证 wrap_socket 接收了原域名作为 server_hostname
        wrap_calls: list[str] = []

        class _PassthroughSSLContext:
            def wrap_socket(self, sock: socket.socket, *, server_hostname: str) -> socket.socket:
                wrap_calls.append(server_hostname)
                return sock

        self.sock = _PassthroughSSLContext().wrap_socket(
            client_sock, server_hostname=self._server_hostname
        )
        assert wrap_calls == [self._server_hostname]

        t = threading.Thread(target=responder, args=(server_sock,), daemon=True)
        t.start()
        server_threads.append(t)

    # 场景 A：302 跳转声明 50MB Content-Length 但不发正文并保持对端打开 ——
    # 若客户端试图读取/排空 302 响应体将立刻卡死超时；读取 0 字节立即关闭则瞬间跳到第 2 跳成功下载！
    def _connect_redirect_zero_body(self: _PinnedHTTPSConnection) -> None:
        ip = self._connect_ip

        def _serve_hop(srv_sock: socket.socket) -> None:
            nonlocal redirect_body_sent
            try:
                srv_sock.settimeout(2.0)
                req_raw = b""
                while b"\r\n\r\n" not in req_raw:
                    chunk = srv_sock.recv(4096)
                    if not chunk:
                        break
                    req_raw += chunk
                if ip == "93.184.216.34":
                    assert b"Host: sns-webpic-qc.xhscdn.com\r\n" in req_raw
                    hdr = (
                        b"HTTP/1.1 302 Found\r\n"
                        b"Location: https://img.exact-allow.test/real.png\r\n"
                        b"Content-Length: 52428800\r\n"
                        b"Set-Cookie: sid=must_not_forward\r\n"
                        b"\r\n"
                    )
                    srv_sock.sendall(hdr)
                    # 等待客户端主动关闭连接（不发任何 body 字节，若客户端读 body 会超时）
                    after = srv_sock.recv(16)
                    assert after == b""
                else:
                    assert b"Host: img.exact-allow.test\r\n" in req_raw
                    assert b"Cookie:" not in req_raw and b"cookie:" not in req_raw
                    resp = (
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: image/png\r\n"
                        + f"Content-Length: {len(PNG_BYTES)}\r\n\r\n".encode("ascii")
                        + PNG_BYTES
                    )
                    srv_sock.sendall(resp)
            finally:
                srv_sock.close()

        _attach_wire_server(self, _serve_hop)

    monkeypatch.setattr(_PinnedHTTPSConnection, "connect", _connect_redirect_zero_body)

    dl = download_image(
        "https://sns-webpic-qc.xhscdn.com/hop302.png",
        tmp_path / "wire_ok",
        0,
        allowed_hosts=ALLOWED_HOSTS,
        max_bytes=1024 * 1024,
        timeout=1.5,
    )
    for t in server_threads:
        t.join(timeout=2.0)

    assert redirect_body_sent == 0
    assert dl.ext == ".png" and dl.path.read_bytes() == PNG_BYTES
    assert recorded_connections == [
        ("93.184.216.34", "sns-webpic-qc.xhscdn.com"),
        ("93.184.216.35", "img.exact-allow.test"),
    ]

    # 场景 B：第 2 跳 DNS 解析到内网 10.0.0.1 时立即拒绝
    dns_map["img.exact-allow.test"] = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 443))
    ]
    with pytest.raises(ValueError, match="非公网"):
        download_image(
            "https://sns-webpic-qc.xhscdn.com/hop302.png",
            tmp_path / "wire_hop2_block",
            0,
            allowed_hosts=ALLOWED_HOSTS,
            max_bytes=1024 * 1024,
            timeout=1.5,
        )

    # 场景 C：全链路共享 deadline 总超时预算（单跳 0.14s < 0.22s，累计 > 0.22s 必抛 TimeoutError）
    dns_map["img.exact-allow.test"] = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.35", 443))
    ]

    def _connect_slow_chain(self: _PinnedHTTPSConnection) -> None:
        ip = self._connect_ip

        def _serve_slow(srv_sock: socket.socket) -> None:
            try:
                srv_sock.settimeout(2.0)
                req_raw = b""
                while b"\r\n\r\n" not in req_raw:
                    chunk = srv_sock.recv(4096)
                    if not chunk:
                        break
                    req_raw += chunk
                time.sleep(0.14)
                if ip == "93.184.216.34":
                    srv_sock.sendall(
                        b"HTTP/1.1 302 Found\r\n"
                        b"Location: https://img.exact-allow.test/slow.png\r\n\r\n"
                    )
                else:
                    srv_sock.sendall(b"HTTP/1.1 200 OK\r\n\r\n" + PNG_BYTES[:8])
                    time.sleep(0.14)
                    srv_sock.sendall(PNG_BYTES[8:])
            except OSError:
                pass
            finally:
                srv_sock.close()

        _attach_wire_server(self, _serve_slow)

    monkeypatch.setattr(_PinnedHTTPSConnection, "connect", _connect_slow_chain)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        download_image(
            "https://sns-webpic-qc.xhscdn.com/slow.png",
            tmp_path / "wire_timeout",
            0,
            allowed_hosts=ALLOWED_HOSTS,
            max_bytes=1024 * 1024,
            timeout=0.22,
        )
    assert time.monotonic() - started < 1.0

    # 同步 DNS 挂起超过总预算时也必须按时触发 TimeoutError
    def _stalled_dns(host: str, port: int, *args: Any, **kwargs: Any) -> list[Any]:
        time.sleep(0.5)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(socket, "getaddrinfo", _stalled_dns)
    dns_start = time.monotonic()
    with pytest.raises(TimeoutError, match="DNS"):
        download_image(
            "https://sns-webpic-qc.xhscdn.com/stalled_dns.png",
            tmp_path / "dns_timeout",
            0,
            allowed_hosts=ALLOWED_HOSTS,
            max_bytes=1024 * 1024,
            timeout=0.1,
        )
    assert time.monotonic() - dns_start < 0.45

    # 慢速持续滴流响应体（每 45ms 送一小段）在 160ms 总预算下必须准时触发 TimeoutError
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))
        ],
    )

    def _connect_trickle(self: _PinnedHTTPSConnection) -> None:
        def _serve_trickle(srv_sock: socket.socket) -> None:
            try:
                req_raw = b""
                while b"\r\n\r\n" not in req_raw:
                    chunk = srv_sock.recv(4096)
                    if not chunk:
                        break
                    req_raw += chunk
                srv_sock.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 4096\r\nConnection: close\r\n\r\n"
                )
                time.sleep(0.045)
                srv_sock.sendall(PNG_BYTES[:16])
                for _ in range(20):
                    time.sleep(0.045)
                    srv_sock.sendall(b"\x00" * 16)
            except OSError:
                pass
            finally:
                srv_sock.close()

        _attach_wire_server(self, _serve_trickle)

    monkeypatch.setattr(_PinnedHTTPSConnection, "connect", _connect_trickle)
    t_trickle = time.monotonic()
    with pytest.raises(TimeoutError):
        download_image(
            "https://sns-webpic-qc.xhscdn.com/trickle.png",
            tmp_path / "trickle_timeout",
            0,
            allowed_hosts=ALLOWED_HOSTS,
            max_bytes=1024 * 1024,
            timeout=0.16,
        )
    assert time.monotonic() - t_trickle < 0.35

    # chunked 分块长度行逐字节分段滴流（如 '1' -> '0' -> '\r' -> '\n'）同样必须在 160ms 内硬截止
    def _connect_chunk_line_trickle(self: _PinnedHTTPSConnection) -> None:
        def _serve_chunk_line(srv_sock: socket.socket) -> None:
            try:
                req_raw = b""
                while b"\r\n\r\n" not in req_raw:
                    chunk = srv_sock.recv(4096)
                    if not chunk:
                        break
                    req_raw += chunk
                srv_sock.sendall(
                    b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
                )
                # 先送合法 PNG 首块，再在第二块的长度行逐字节慢速滴流
                srv_sock.sendall(f"{len(PNG_BYTES[:16]):x}\r\n".encode() + PNG_BYTES[:16] + b"\r\n")
                for piece in (b"1", b"0", b"\r", b"\n", b"\x00" * 16, b"\r\n", b"0\r\n\r\n"):
                    time.sleep(0.05)
                    srv_sock.sendall(piece)
            except OSError:
                pass
            finally:
                srv_sock.close()

        _attach_wire_server(self, _serve_chunk_line)

    monkeypatch.setattr(_PinnedHTTPSConnection, "connect", _connect_chunk_line_trickle)
    t_chunk = time.monotonic()
    with pytest.raises(TimeoutError):
        download_image(
            "https://sns-webpic-qc.xhscdn.com/chunk_line_trickle.png",
            tmp_path / "chunk_line_timeout",
            0,
            allowed_hosts=ALLOWED_HOSTS,
            max_bytes=1024 * 1024,
            timeout=0.16,
        )
    assert time.monotonic() - t_chunk < 0.25
