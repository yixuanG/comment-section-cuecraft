"""本机旁观工作台后端：纯标准库 ThreadingHTTPServer，仅绑 127.0.0.1。

安全防线：
1. 仅监听 127.0.0.1，所有请求（GET / POST）强制校验 Host 头防 DNS 重绑定。
2. 每次启动生成 24 字节随机令牌注入 HTML meta；所有业务读写统一走 POST /api/*，
   强制校验 Host + Origin + X-Cuecraft-Token（常量时间比对）+ 256KB 请求体上限。
3. 图片走 GET /img/<platform>/<note_id>/<idx>?t=<token>，校验 Host、令牌、Sec-Fetch-Site，
   仅按白名单参数现拼本地缓存路径，响应附带 Cross-Origin-Resource-Policy: same-origin。
4. 多线程请求各自独立打开并关闭 SQLite 连接，绝不跨线程共享连接。
5. 阶段 1（observe）服务端强制纯净：不返回草稿、禁止生成草稿、拒绝带草稿关联的观察写入。
"""

from __future__ import annotations

import contextlib
import html
import inspect
import json
import os
import re
import secrets
import sqlite3
import stat
import sys
import threading
import webbrowser
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from . import db
from .config import Config, ConfigError
from .errors import ConflictError, CuecraftError
from .models import (
    OBSERVATION_ACTIONS,
    PLATFORMS,
    QUEUE_STATUSES,
    SAFE_NOTE_ID_RE,
    VISIBILITY_CHECKERS,
    VISIBILITY_RESULTS,
    KeywordProfile,
    Observation,
)
from .sources import manual

TOKEN_HEADER = "X-Cuecraft-Token"
MAX_BODY = 256 * 1024

HTML_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' blob:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'; "
    "form-action 'none'"
)
DEFAULT_CSP = "default-src 'none'; frame-ancestors 'none'"

_IMAGE_EXT_MIMES: tuple[tuple[str, str], ...] = (
    ("jpg", "image/jpeg"),
    ("png", "image/png"),
    ("webp", "image/webp"),
    ("gif", "image/gif"),
)
_IDX_RE = re.compile(r"^[0-9]{1,4}$")
_STRIP_QUERY_KEYS = frozenset({"xsec_token", "xsec_source"})
_IMAGE_READ_CHUNK = 64 * 1024
_SQLITE_INT64_MIN = -(2**63)
_SQLITE_INT64_MAX = 2**63 - 1

DraftCallback = Callable[..., Any]


class WorkbenchServer(ThreadingHTTPServer):
    """带随机访问令牌属性的本机多线程 HTTP 服务。"""

    daemon_threads = True
    token: str
    cfg: Config


def _read_ui_asset(filename: str) -> str | None:
    local_file = Path(__file__).resolve().parent / "ui" / filename
    if local_file.is_file():
        try:
            return local_file.read_text(encoding="utf-8")
        except OSError:
            return None
    if not __package__:
        return None
    try:
        return resources.files(__package__).joinpath("ui", filename).read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return None


def _render_index_html(token: str) -> str:
    raw = _read_ui_asset("index.html")
    if raw is None:
        raw = (
            '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            "<title>Cuecraft 工作台</title></head>"
            "<body><p>未找到界面文件 ui/index.html。</p></body></html>"
        )
    escaped_token = html.escape(token, quote=True)
    meta_tag = f'<meta name="cuecraft-token" content="{escaped_token}">'
    if "<head>" in raw:
        return raw.replace("<head>", f"<head>\n  {meta_tag}", 1)
    return meta_tag + raw


def _sanitize_public_url(raw_url: str) -> str:
    """移除原帖链接中可能夹带的小号临时凭证参数，避免主号打开时产生关联。"""
    url = raw_url.strip()
    if not url:
        return ""
    sp = urlsplit(url)
    if sp.scheme.lower() not in ("http", "https"):
        return url
    if not sp.query:
        return url
    pairs = [
        (k, v)
        for k, v in parse_qsl(sp.query, keep_blank_values=True)
        if k.lower() not in _STRIP_QUERY_KEYS
    ]
    new_query = urlencode(pairs)
    return urlunsplit((sp.scheme, sp.netloc, sp.path, new_query, ""))


def _open_cached_image_fd(
    images_dir: Path,
    platform: str,
    note_id: str,
    idx: int,
    *,
    max_bytes: int,
) -> tuple[int, str] | None:
    """仅按白名单参数逐级使用 O_DIRECTORY|O_NOFOLLOW + dir_fd 打开并对同一 fd 执行 fstat 校验。"""
    if (
        platform not in PLATFORMS
        or not SAFE_NOTE_ID_RE.fullmatch(note_id)
        or isinstance(idx, bool)
        or not isinstance(idx, int)
        or idx < 0
        or max_bytes <= 0
    ):
        return None
    try:
        if images_dir.is_symlink():
            return None
        root = images_dir.resolve()
    except OSError:
        return None

    open_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    dir_flags = getattr(os, "O_RDONLY", 0) | getattr(os, "O_DIRECTORY", 0) | getattr(
        os, "O_NOFOLLOW", 0
    )
    supports_dir_fd = hasattr(os, "O_DIRECTORY") and os.open in os.supports_dir_fd

    if supports_dir_fd:
        root_fd: int | None = None
        plat_fd: int | None = None
        note_fd: int | None = None
        try:
            root_fd = os.open(root, dir_flags)
            plat_fd = os.open(platform, dir_flags, dir_fd=root_fd)
            note_fd = os.open(note_id, dir_flags, dir_fd=plat_fd)
            for ext, mime in _IMAGE_EXT_MIMES:
                try:
                    fd = os.open(f"{idx}.{ext}", open_flags, dir_fd=note_fd)
                except OSError:
                    continue
                try:
                    st = os.fstat(fd)
                    if not stat.S_ISREG(st.st_mode) or st.st_size < 0 or st.st_size > max_bytes:
                        os.close(fd)
                        continue
                except OSError:
                    with contextlib.suppress(OSError):
                        os.close(fd)
                    continue
                return fd, mime
            return None
        except OSError:
            return None
        finally:
            for dfd in (note_fd, plat_fd, root_fd):
                if dfd is not None:
                    with contextlib.suppress(OSError):
                        os.close(dfd)

    plat_dir = root / platform
    note_dir = plat_dir / note_id
    try:
        if plat_dir.is_symlink() or note_dir.is_symlink():
            return None
    except OSError:
        return None
    for ext, mime in _IMAGE_EXT_MIMES:
        candidate = note_dir / f"{idx}.{ext}"
        try:
            fd = os.open(candidate, open_flags)
        except OSError:
            continue
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size < 0 or st.st_size > max_bytes:
                os.close(fd)
                continue
        except OSError:
            with contextlib.suppress(OSError):
                os.close(fd)
            continue
        return fd, mime
    return None


def _probe_cached_image_mime(
    images_dir: Path,
    platform: str,
    note_id: str,
    idx: int,
    *,
    max_bytes: int,
) -> str | None:
    opened = _open_cached_image_fd(
        images_dir, platform, note_id, idx, max_bytes=max_bytes
    )
    if opened is None:
        return None
    fd, mime = opened
    with contextlib.suppress(OSError):
        os.close(fd)
    return mime


def _read_cached_image_bytes(
    images_dir: Path,
    platform: str,
    note_id: str,
    idx: int,
    *,
    max_bytes: int,
) -> tuple[bytes, str] | None:
    opened = _open_cached_image_fd(
        images_dir, platform, note_id, idx, max_bytes=max_bytes
    )
    if opened is None:
        return None
    fd, mime = opened
    chunks: list[bytes] = []
    total = 0
    try:
        while True:
            chunk = os.read(fd, _IMAGE_READ_CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None
            chunks.append(chunk)
    except OSError:
        return None
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
    return b"".join(chunks), mime


def _parse_json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    return parsed if isinstance(parsed, list) else []


def _serialize_cue_row(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    out.pop("xsec_token", None)
    out.pop("xsec_source", None)
    out["url"] = _sanitize_public_url(str(out.get("url") or ""))
    out["tags"] = [str(t) for t in _parse_json_list(out.get("tags_json"))]
    return out


def _serialize_draft(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    d = dict(row)
    d["evidence"] = _parse_json_list(d.get("evidence_json"))
    return d


def _invoke_draft_callback(
    draft_callback: DraftCallback,
    cfg: Config,
    conn: sqlite3.Connection,
    profile: KeywordProfile,
    platform: str,
    note_id: str,
    skill_row: sqlite3.Row,
) -> dict[str, Any]:
    sig = inspect.signature(draft_callback)
    positional = [
        p
        for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())

    if len(positional) == 5:
        res = draft_callback(cfg, conn, profile.slug, platform, note_id)
    elif len(positional) == 4:
        first_name = positional[0].name.lower()
        if first_name in ("cfg", "config"):
            res = draft_callback(cfg, profile.slug, platform, note_id)
        else:
            res = draft_callback(conn, profile.slug, platform, note_id)
    elif len(positional) == 3 or has_varargs:
        res = draft_callback(profile.slug, platform, note_id)
    else:
        res = draft_callback(profile.slug, platform, note_id)

    saved = db.latest_draft(conn, profile.slug, platform, note_id)
    if saved is not None:
        return _serialize_draft(saved)

    version_id = int(skill_row["version_id"])
    default_model = cfg.llm.model or "custom"
    if isinstance(res, str) and res.strip():
        db.save_draft(
            conn,
            profile_key=profile.slug,
            platform=platform,
            note_id=note_id,
            skill_version_id=version_id,
            model=default_model,
            prompt_hash="",
            draft_text=res.strip(),
        )
    elif (
        isinstance(res, tuple)
        and len(res) == 2
        and isinstance(res[0], str)
        and res[0].strip()
    ):
        db.save_draft(
            conn,
            profile_key=profile.slug,
            platform=platform,
            note_id=note_id,
            skill_version_id=version_id,
            model=default_model,
            prompt_hash=str(res[1] or ""),
            draft_text=res[0].strip(),
        )
    elif isinstance(res, dict):
        if "draft_id" in res:
            return res
        draft_text = str(res.get("draft_text") or "").strip()
        if draft_text:
            evidence = res.get("evidence")
            db.save_draft(
                conn,
                profile_key=profile.slug,
                platform=platform,
                note_id=note_id,
                skill_version_id=version_id,
                model=str(res.get("model") or default_model),
                prompt_hash=str(res.get("prompt_hash") or ""),
                draft_text=draft_text,
                evidence=evidence if isinstance(evidence, list) else None,
            )

    saved = db.latest_draft(conn, profile.slug, platform, note_id)
    if saved is None:
        raise CuecraftError("起草回调未能生成有效的草稿记录")
    return _serialize_draft(saved)


class _BadRequestError(Exception):
    pass


class _NotFoundError(Exception):
    pass


class _ForbiddenError(Exception):
    pass


def _expect_str_arg(payload: dict[str, Any], key: str, *, required: bool = False) -> str:
    val = payload.get(key)
    if val is None:
        if required:
            raise _BadRequestError(f"缺少必填参数：{key}")
        return ""
    if not isinstance(val, str):
        raise _BadRequestError(f"参数 {key} 必须是字符串")
    if required and not val.strip():
        raise _BadRequestError(f"参数 {key} 不能为空")
    return val


def _expect_opt_int(payload: dict[str, Any], key: str, *, default: int | None = None) -> int | None:
    val = payload.get(key, default)
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int):
        raise _BadRequestError(f"参数 {key} 必须是整数")
    if val < _SQLITE_INT64_MIN or val > _SQLITE_INT64_MAX:
        raise OverflowError(f"参数 {key} 超出 64 位整数范围")
    return val


def _validate_cue_key(payload: dict[str, Any]) -> tuple[str, str]:
    platform = _expect_str_arg(payload, "platform", required=True).strip()
    note_id = _expect_str_arg(payload, "note_id", required=True).strip()
    if platform not in PLATFORMS:
        raise _BadRequestError(f"不支持的平台：{platform}")
    if not SAFE_NOTE_ID_RE.fullmatch(note_id):
        raise _BadRequestError(f"note_id 格式不合法：{note_id}")
    return platform, note_id


def _make_handler(
    cfg: Config,
    port_holder: dict[str, int],
    token: str,
    draft_callback: DraftCallback | None,
) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "cuecraft-workbench"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _allowed_hosts(self) -> set[str]:
            port = port_holder["port"]
            return {f"127.0.0.1:{port}", f"localhost:{port}"}

        def _host_ok(self) -> bool:
            return (self.headers.get("Host") or "") in self._allowed_hosts()

        def _origin_ok(self) -> bool:
            host = self.headers.get("Host") or ""
            origin = self.headers.get("Origin") or ""
            if not host or not origin:
                return False
            return host in self._allowed_hosts() and origin == f"http://{host}"

        def _send(
            self,
            status: int | HTTPStatus,
            body: bytes,
            content_type: str,
            *,
            csp: str = DEFAULT_CSP,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(int(status))
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", csp)
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int | HTTPStatus, value: Any) -> None:
            raw = json.dumps(value, ensure_ascii=False).encode("utf-8")
            self._send(status, raw, "application/json; charset=utf-8")

        def do_GET(self) -> None:
            if not self._host_ok():
                self._send(HTTPStatus.FORBIDDEN, b"forbidden", "text/plain; charset=utf-8")
                return

            parsed = urlsplit(self.path)
            raw_path = parsed.path
            if ".." in raw_path or ".." in unquote(raw_path):
                self._send(
                    HTTPStatus.FORBIDDEN,
                    b"forbidden",
                    "text/plain; charset=utf-8",
                    extra_headers={"Cross-Origin-Resource-Policy": "same-origin"},
                )
                return

            if raw_path in ("/", "/index.html"):
                body = _render_index_html(token).encode("utf-8")
                self._send(
                    HTTPStatus.OK,
                    body,
                    "text/html; charset=utf-8",
                    csp=HTML_CSP,
                )
                return

            if raw_path == "/app.js":
                js = _read_ui_asset("app.js")
                if js is None:
                    self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain; charset=utf-8")
                    return
                self._send(
                    HTTPStatus.OK,
                    js.encode("utf-8"),
                    "application/javascript; charset=utf-8",
                )
                return

            if raw_path == "/img" or raw_path.startswith("/img/"):
                self._handle_image_get(raw_path, parsed.query)
                return

            self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain; charset=utf-8")

        def _handle_image_get(self, raw_path: str, raw_query: str) -> None:
            corp = {"Cross-Origin-Resource-Policy": "same-origin"}

            sec_fetch_site = self.headers.get("Sec-Fetch-Site")
            if sec_fetch_site is not None and sec_fetch_site.strip().lower() not in (
                "same-origin",
                "none",
            ):
                self._send(
                    HTTPStatus.FORBIDDEN,
                    b"forbidden",
                    "text/plain; charset=utf-8",
                    extra_headers=corp,
                )
                return

            query = parse_qs(raw_query, keep_blank_values=True)
            t_list = query.get("t") or []
            given_token = t_list[0] if len(t_list) == 1 else ""
            if not given_token or not secrets.compare_digest(given_token, token):
                self._send(
                    HTTPStatus.FORBIDDEN,
                    b"forbidden",
                    "text/plain; charset=utf-8",
                    extra_headers=corp,
                )
                return

            parts = raw_path.split("/")
            if len(parts) != 5:
                self._send(
                    HTTPStatus.FORBIDDEN,
                    b"forbidden",
                    "text/plain; charset=utf-8",
                    extra_headers=corp,
                )
                return

            platform = unquote(parts[2])
            note_id = unquote(parts[3])
            idx_raw = unquote(parts[4])
            if (
                platform not in PLATFORMS
                or not SAFE_NOTE_ID_RE.fullmatch(note_id)
                or not _IDX_RE.fullmatch(idx_raw)
            ):
                self._send(
                    HTTPStatus.FORBIDDEN,
                    b"forbidden",
                    "text/plain; charset=utf-8",
                    extra_headers=corp,
                )
                return

            loaded = _read_cached_image_bytes(
                cfg.images_dir,
                platform,
                note_id,
                int(idx_raw),
                max_bytes=cfg.images.max_bytes,
            )
            if loaded is None:
                self._send(
                    HTTPStatus.NOT_FOUND,
                    b"not found",
                    "text/plain; charset=utf-8",
                    extra_headers=corp,
                )
                return

            data, mime = loaded
            self._send(HTTPStatus.OK, data, mime, extra_headers=corp)

        def do_POST(self) -> None:
            given_token = self.headers.get(TOKEN_HEADER) or ""
            if not (
                self._host_ok()
                and self._origin_ok()
                and bool(given_token)
                and secrets.compare_digest(given_token, token)
            ):
                self._json(HTTPStatus.FORBIDDEN, {"error": "只接受本机工作台发来的请求"})
                return

            if self.headers.get("Transfer-Encoding") is not None:
                self._json(HTTPStatus.BAD_REQUEST, {"error": "不支持分块请求体"})
                return

            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                length = 0
            else:
                try:
                    length = int(raw_len)
                except ValueError:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "Content-Length 不合法"})
                    return

            if length < 0:
                self._json(HTTPStatus.BAD_REQUEST, {"error": "Content-Length 不能为负数"})
                return
            if length > MAX_BODY:
                self._json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    {"error": "请求体超过 256KB 上限"},
                )
                return

            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(raw_body or b"{}")
            except ValueError:
                self._json(HTTPStatus.BAD_REQUEST, {"error": "请求体不是合法的 JSON"})
                return
            if not isinstance(payload, dict):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "请求参数必须是 JSON 对象"})
                return

            route = urlsplit(self.path).path
            try:
                with contextlib.closing(db.connect(cfg.db_path)) as conn:
                    result = self._dispatch_api(conn, route, payload)
            except _ForbiddenError as e:
                self._json(HTTPStatus.FORBIDDEN, {"error": str(e)})
                return
            except _NotFoundError as e:
                self._json(HTTPStatus.NOT_FOUND, {"error": str(e)})
                return
            except ConflictError as e:
                self._json(
                    HTTPStatus.CONFLICT,
                    {"error": str(e) or "并发状态冲突，请刷新后重试"},
                )
                return
            except (_BadRequestError, ConfigError) as e:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
                return
            except OverflowError:
                self._json(HTTPStatus.BAD_REQUEST, {"error": "整数参数超出有效范围"})
                return
            except sqlite3.OperationalError as e:
                self._json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"error": f"数据库暂时繁忙，请稍后重试（{e}）"},
                )
                return

            if result is not None:
                status_code, body_obj = result
                self._json(status_code, body_obj)

        def _resolve_profile(self, payload: dict[str, Any]) -> KeywordProfile:
            raw_key = _expect_str_arg(payload, "profile_key", required=True).strip()
            return cfg.resolve_profile(raw_key)

        def _dispatch_api(
            self,
            conn: sqlite3.Connection,
            route: str,
            payload: dict[str, Any],
        ) -> tuple[HTTPStatus, dict[str, Any]]:
            if route == "/api/meta":
                return HTTPStatus.OK, self._api_meta(conn)
            if route == "/api/queue":
                return HTTPStatus.OK, self._api_queue(conn, payload)
            if route == "/api/cue":
                return HTTPStatus.OK, self._api_cue(conn, payload)
            if route == "/api/observe":
                return HTTPStatus.OK, self._api_observe(conn, payload)
            if route == "/api/delivery/posted":
                return HTTPStatus.OK, self._api_delivery_posted(conn, payload)
            if route == "/api/delivery/check":
                return HTTPStatus.OK, self._api_delivery_check(conn, payload)
            if route == "/api/import":
                return HTTPStatus.OK, self._api_import(conn, payload)
            if route == "/api/draft":
                return self._api_draft(conn, payload)
            raise _NotFoundError(f"没有这个接口：{route}")

        def _api_meta(self, conn: sqlite3.Connection) -> dict[str, Any]:
            profiles_out: list[dict[str, Any]] = []
            for prof in cfg.profiles.values():
                applied = db.latest_applied_skill(conn, prof.slug)
                profiles_out.append(
                    {
                        "slug": prof.slug,
                        "name": prof.name,
                        "description": prof.description,
                        "platform": prof.platform,
                        "mode": prof.mode,
                        "account_label": prof.account_label,
                        "skip_reasons": list(prof.skip_reasons),
                        "keywords": list(prof.keywords),
                        "has_applied_skill": applied is not None,
                    }
                )

            cooldowns: dict[str, dict[str, Any]] = {}
            for plat in PLATFORMS:
                row = db.active_cooldown(conn, plat)
                if row is not None:
                    cooldowns[plat] = dict(row)
            first_cooldown = next(iter(cooldowns.values()), None)

            return {
                "profiles": profiles_out,
                "summary": db.counts_summary(conn),
                "active_cooldown": first_cooldown,
                "active_cooldowns": cooldowns,
            }

        def _api_queue(
            self, conn: sqlite3.Connection, payload: dict[str, Any]
        ) -> dict[str, Any]:
            profile = self._resolve_profile(payload)
            status = _expect_str_arg(payload, "status").strip() or "new"
            if status != "all" and status not in QUEUE_STATUSES:
                raise _BadRequestError(f"不支持的队列状态筛选：{status}")
            search = _expect_str_arg(payload, "search")
            limit = _expect_opt_int(payload, "limit", default=50)
            offset = _expect_opt_int(payload, "offset", default=0)
            assert limit is not None and offset is not None
            if not 1 <= limit <= 200:
                raise _BadRequestError("limit 须在 1 到 200 之间")
            if offset < 0:
                raise _BadRequestError("offset 不能小于 0")

            rows = db.queue(
                conn,
                profile.slug,
                status=status,
                limit=limit,
                offset=offset,
                search=search,
            )
            items = [_serialize_cue_row(dict(r)) for r in rows]

            counts: dict[str, int] = {s: 0 for s in QUEUE_STATUSES}
            for crow in conn.execute(
                """SELECT status, COUNT(*) AS cnt
                   FROM profile_cues
                   WHERE profile_key=?
                   GROUP BY status""",
                (profile.slug,),
            ).fetchall():
                st = str(crow["status"])
                if st in counts:
                    counts[st] = int(crow["cnt"])
            counts["all"] = sum(counts[s] for s in QUEUE_STATUSES)

            return {
                "profile_key": profile.slug,
                "status": status,
                "items": items,
                "counts": counts,
            }

        def _api_cue(
            self, conn: sqlite3.Connection, payload: dict[str, Any]
        ) -> dict[str, Any]:
            profile = self._resolve_profile(payload)
            platform, note_id = _validate_cue_key(payload)
            detail = db.get_cue_detail(conn, profile.slug, platform, note_id)
            if detail is None:
                raise _NotFoundError("找不到该分组队列条目")

            cue_out = _serialize_cue_row(detail["cue"])
            images_out: list[dict[str, Any]] = []
            for img in detail["images"]:
                idx = int(img["idx"])
                cached_mime = _probe_cached_image_mime(
                    cfg.images_dir,
                    platform,
                    note_id,
                    idx,
                    max_bytes=cfg.images.max_bytes,
                )
                has_local = img.get("fetch_status") == "ok" and cached_mime is not None
                local_url = (
                    f"/img/{platform}/{note_id}/{idx}?t={token}" if has_local else None
                )
                images_out.append(
                    {
                        "idx": idx,
                        "local_url": local_url,
                        "mime": (
                            cached_mime
                            if cached_mime is not None
                            else str(img.get("mime") or "")
                        ),
                        "bytes": img.get("bytes"),
                        "fetch_status": str(img.get("fetch_status") or "pending"),
                        "fetch_error": str(img.get("fetch_error") or ""),
                        "ocr_text": str(img.get("ocr_text") or ""),
                        "ocr_backend": str(img.get("ocr_backend") or ""),
                        "ocr_status": str(img.get("ocr_status") or "pending"),
                    }
                )

            draft_out: dict[str, Any] | None = None
            if profile.mode == "assist":
                drow = db.latest_draft(conn, profile.slug, platform, note_id)
                if drow is not None:
                    draft_out = _serialize_draft(drow)

            if profile.mode == "observe":
                observations_out = [
                    {**obs, "draft_id": None, "draft_visible": 0}
                    for obs in detail["observations"]
                ]
            else:
                observations_out = detail["observations"]

            has_applied = db.latest_applied_skill(conn, profile.slug) is not None
            return {
                "profile_key": profile.slug,
                "mode": profile.mode,
                "has_applied_skill": has_applied,
                "cue": cue_out,
                "images": images_out,
                "comments": detail["comments"],
                "observations": observations_out,
                "deliveries": detail["deliveries"],
                "draft": draft_out,
            }

        def _api_observe(
            self, conn: sqlite3.Connection, payload: dict[str, Any]
        ) -> dict[str, Any]:
            profile = self._resolve_profile(payload)
            platform, note_id = _validate_cue_key(payload)
            action = _expect_str_arg(payload, "action", required=True).strip()
            if action not in OBSERVATION_ACTIONS:
                raise _BadRequestError(f"不支持的观察动作：{action}")

            client_action_id = _expect_str_arg(
                payload, "client_action_id", required=True
            ).strip()
            if len(client_action_id) > 128:
                raise _BadRequestError("client_action_id 长度不能超过 128")

            raw_draft_id = payload.get("draft_id")
            raw_draft_visible = payload.get("draft_visible", False)
            if profile.mode == "observe" and (
                raw_draft_id is not None or bool(raw_draft_visible)
            ):
                raise _ForbiddenError("阶段 1（observe）旁观模式禁止关联或展示 AI 草稿")

            draft_id = _expect_opt_int(payload, "draft_id")
            if not isinstance(raw_draft_visible, bool):
                raise _BadRequestError("参数 draft_visible 必须是布尔值")
            draft_visible = raw_draft_visible if profile.mode == "assist" else False

            human_reply = _expect_str_arg(payload, "human_reply")
            skip_reason = _expect_str_arg(payload, "skip_reason")
            human_note = _expect_str_arg(payload, "human_note")
            supersedes_obs_id = _expect_opt_int(payload, "supersedes_obs_id")

            in_queue = conn.execute(
                """SELECT 1 FROM profile_cues
                   WHERE profile_key=? AND platform=? AND note_id=?""",
                (profile.slug, platform, note_id),
            ).fetchone()
            if in_queue is None:
                raise _NotFoundError("该帖子不在当前分组队列中")

            if draft_id is not None:
                d_ok = conn.execute(
                    """SELECT 1 FROM drafts
                       WHERE draft_id=? AND profile_key=? AND platform=? AND note_id=?""",
                    (draft_id, profile.slug, platform, note_id),
                ).fetchone()
                if d_ok is None:
                    raise _BadRequestError("关联的 draft_id 不属于当前分组条目")

            if supersedes_obs_id is not None:
                s_ok = conn.execute(
                    """SELECT 1 FROM observations
                       WHERE obs_id=? AND profile_key=? AND platform=? AND note_id=?""",
                    (supersedes_obs_id, profile.slug, platform, note_id),
                ).fetchone()
                if s_ok is None:
                    raise _BadRequestError("supersedes_obs_id 不属于当前分组条目")

            try:
                obs = Observation(
                    profile_key=profile.slug,
                    platform=platform,
                    note_id=note_id,
                    action=action,
                    phase=profile.mode,
                    client_action_id=client_action_id,
                    draft_id=draft_id,
                    draft_visible=draft_visible,
                    human_reply=human_reply,
                    skip_reason=skip_reason,
                    human_note=human_note,
                    supersedes_obs_id=supersedes_obs_id,
                    account_label=profile.account_label,
                )
            except ValueError as e:
                raise _BadRequestError(str(e)) from e

            siblings = [
                p.slug
                for p in cfg.profiles.values()
                if p.account_label == profile.account_label
            ]
            obs_id = db.record_observation(
                conn, obs, sibling_profiles_same_account=siblings
            )

            deliv_row = conn.execute(
                "SELECT delivery_id FROM deliveries WHERE obs_id=?",
                (obs_id,),
            ).fetchone()
            delivery_id = int(deliv_row["delivery_id"]) if deliv_row is not None else None

            pc_row = conn.execute(
                """SELECT status FROM profile_cues
                   WHERE profile_key=? AND platform=? AND note_id=?""",
                (profile.slug, platform, note_id),
            ).fetchone()
            status = (
                str(pc_row["status"])
                if pc_row is not None
                else ("handed_off" if action == "reply" else "skipped")
            )
            return {
                "obs_id": obs_id,
                "delivery_id": delivery_id,
                "status": status,
            }

        def _api_delivery_posted(
            self, conn: sqlite3.Connection, payload: dict[str, Any]
        ) -> dict[str, Any]:
            delivery_id = _expect_opt_int(payload, "delivery_id")
            if delivery_id is None or delivery_id <= 0:
                raise _BadRequestError("缺少有效的 delivery_id")

            raw_posted_text = payload.get("posted_text")
            if raw_posted_text is not None and not isinstance(raw_posted_text, str):
                raise _BadRequestError("参数 posted_text 必须是字符串")
            posted_text = (
                raw_posted_text.strip() or None
                if isinstance(raw_posted_text, str)
                else None
            )
            posted_comment_id = _expect_str_arg(payload, "posted_comment_id").strip()

            try:
                db.mark_posted(
                    conn,
                    delivery_id,
                    posted_text=posted_text,
                    posted_comment_id=posted_comment_id or None,
                )
            except LookupError as e:
                raise _NotFoundError(str(e)) from e

            row = conn.execute(
                "SELECT * FROM deliveries WHERE delivery_id=?",
                (delivery_id,),
            ).fetchone()
            return {
                "delivery_id": delivery_id,
                "status": str(row["status"]) if row is not None else "posted",
                "delivery": dict(row) if row is not None else None,
            }

        def _api_delivery_check(
            self, conn: sqlite3.Connection, payload: dict[str, Any]
        ) -> dict[str, Any]:
            delivery_id = _expect_opt_int(payload, "delivery_id")
            if delivery_id is None or delivery_id <= 0:
                raise _BadRequestError("缺少有效的 delivery_id")

            exists = conn.execute(
                "SELECT 1 FROM deliveries WHERE delivery_id=?",
                (delivery_id,),
            ).fetchone()
            if exists is None:
                raise _NotFoundError(f"找不到交接记录：{delivery_id}")

            result = _expect_str_arg(payload, "result", required=True).strip()
            if result not in VISIBILITY_RESULTS:
                raise _BadRequestError(f"不支持的抽检结果：{result}")

            checker = _expect_str_arg(payload, "checker").strip() or "manual"
            if checker not in VISIBILITY_CHECKERS:
                raise _BadRequestError(f"不支持的抽检方式：{checker}")

            matched_comment_id = _expect_str_arg(payload, "matched_comment_id").strip()
            note = _expect_str_arg(payload, "note").strip()

            check_id = db.add_visibility_check(
                conn,
                delivery_id,
                checker=checker,
                result=result,
                matched_comment_id=matched_comment_id,
                note=note,
            )
            row = conn.execute(
                "SELECT status FROM deliveries WHERE delivery_id=?",
                (delivery_id,),
            ).fetchone()
            return {
                "check_id": check_id,
                "delivery_id": delivery_id,
                "status": str(row["status"]) if row is not None else "unknown",
            }

        def _api_import(
            self, conn: sqlite3.Connection, payload: dict[str, Any]
        ) -> dict[str, Any]:
            profile = self._resolve_profile(payload)
            title = _expect_str_arg(payload, "title").strip()
            body = _expect_str_arg(payload, "body").strip()
            raw_url = _expect_str_arg(payload, "url").strip()
            author_name = _expect_str_arg(payload, "author_name").strip()

            raw_img_texts = payload.get("image_texts")
            image_texts: list[str] = []
            if isinstance(raw_img_texts, str):
                image_texts = [ln.strip() for ln in raw_img_texts.splitlines() if ln.strip()]
            elif isinstance(raw_img_texts, list):
                if not all(isinstance(x, str) for x in raw_img_texts):
                    raise _BadRequestError("参数 image_texts 列表元素必须是字符串")
                image_texts = [x.strip() for x in raw_img_texts if x.strip()]
            elif raw_img_texts is not None:
                raise _BadRequestError("参数 image_texts 必须是字符串列表或多行文本")

            raw_comments = payload.get("comments")
            validated_comments: list[str | dict[str, Any]] = []
            if isinstance(raw_comments, list):
                for item in raw_comments:
                    if isinstance(item, (str, dict)):
                        validated_comments.append(item)
                    else:
                        raise _BadRequestError("参数 comments 元素格式不合法")
            elif raw_comments is not None:
                raise _BadRequestError("参数 comments 必须是列表")

            if not (title or body or raw_url or image_texts):
                raise _BadRequestError("请至少提供标题、正文、原帖链接或图片文字中的一项")

            try:
                platform, note_id, is_new = manual.import_manual_cue(
                    conn,
                    profile,
                    title=title,
                    body=body,
                    url=raw_url,
                    image_texts=image_texts,
                    comments=validated_comments,
                    author_name=author_name,
                    source_keyword="手工导入",
                )
            except ValueError as e:
                raise _BadRequestError(str(e)) from e

            return {
                "platform": platform,
                "note_id": note_id,
                "is_new": bool(is_new),
            }

        def _api_draft(
            self, conn: sqlite3.Connection, payload: dict[str, Any]
        ) -> tuple[HTTPStatus, dict[str, Any]]:
            profile = self._resolve_profile(payload)
            platform, note_id = _validate_cue_key(payload)

            if profile.mode != "assist":
                raise _ForbiddenError(
                    "当前分组处于阶段 1（observe）旁观学习模式，禁止生成 AI 草稿"
                )

            applied_skill = db.latest_applied_skill(conn, profile.slug)
            if applied_skill is None:
                raise _ForbiddenError(
                    f"分组 {profile.slug} 尚无已生效（applied）的 Skill 版本，禁止生成草稿"
                )

            detail = db.get_cue_detail(conn, profile.slug, platform, note_id)
            if detail is None:
                raise _NotFoundError("找不到该分组队列条目")

            existing = db.latest_draft(conn, profile.slug, platform, note_id)
            if existing is not None:
                return HTTPStatus.OK, {
                    "draft": _serialize_draft(existing),
                    "cached": True,
                }

            if draft_callback is None:
                return HTTPStatus.NOT_IMPLEMENTED, {
                    "error": (
                        "当前工作台未挂载在线起草器，请使用命令行运行："
                        f"cuecraft draft --profile {profile.slug}"
                    )
                }

            try:
                draft_obj = _invoke_draft_callback(
                    draft_callback,
                    cfg,
                    conn,
                    profile,
                    platform,
                    note_id,
                    applied_skill,
                )
            except CuecraftError as e:
                return HTTPStatus.BAD_GATEWAY, {"error": f"生成草稿失败：{e}"}

            return HTTPStatus.OK, {"draft": draft_obj, "cached": False}

    return Handler


def make_server(
    cfg: Config,
    *,
    port: int | None = None,
    draft_callback: DraftCallback | None = None,
) -> ThreadingHTTPServer:
    """创建仅监听 127.0.0.1 的本机旁观工作台 HTTP 服务实例。"""
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(db.connect(cfg.db_path)) as init_conn:
        db.init(init_conn)

    bind_port = cfg.workbench.port if port is None else port
    holder: dict[str, int] = {"port": bind_port}
    token = secrets.token_urlsafe(24)
    httpd = WorkbenchServer(
        ("127.0.0.1", bind_port),
        _make_handler(cfg, holder, token, draft_callback),
    )
    httpd.token = token
    httpd.cfg = cfg
    holder["port"] = int(httpd.server_address[1])
    return httpd


def serve(
    cfg: Config,
    *,
    port: int | None = None,
    open_browser: bool = True,
    draft_callback: DraftCallback | None = None,
) -> int:
    """启动本机工作台并阻塞运行直到收到 Ctrl-C。"""
    chosen_port = cfg.workbench.port if port is None else port
    try:
        httpd = make_server(cfg, port=chosen_port, draft_callback=draft_callback)
    except OSError as e:
        print(
            f"端口 {chosen_port} 无法绑定（{e.strerror or e}），请换一个端口重试。",
            file=sys.stderr,
        )
        return 2

    bound_port = int(httpd.server_address[1])
    url = f"http://127.0.0.1:{bound_port}/"
    print(f"旁观工作台已启动：{url}  （仅本机可访问；按 Ctrl-C 停止）")
    if open_browser:
        timer = threading.Timer(0.4, webbrowser.open, args=(url,))
        timer.daemon = True
        timer.start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0
