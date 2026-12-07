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
import re
import secrets
import sqlite3
import sys
import threading
import webbrowser
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from . import db, workbench_ops
from .config import Config, ConfigError
from .errors import ConflictError, CuecraftError
from .models import (
    PLATFORMS,
    QUEUE_STATUSES,
    SAFE_NOTE_ID_RE,
    KeywordProfile,
)
from .workbench_ops import (
    BadRequestError as _BadRequestError,
)
from .workbench_ops import (
    ForbiddenError as _ForbiddenError,
)
from .workbench_ops import (
    NotFoundError as _NotFoundError,
)
from .workbench_ops import (
    expect_opt_int as _expect_opt_int,
)
from .workbench_ops import (
    expect_str_arg as _expect_str_arg,
)
from .workbench_ops import (
    read_cached_image_bytes as _read_cached_image_bytes,
)
from .workbench_ops import (
    serialize_cue_row as _serialize_cue_row,
)
from .workbench_ops import (
    serialize_draft as _serialize_draft,
)
from .workbench_ops import (
    validate_cue_key as _validate_cue_key,
)

# 保持对历史内部 helper 名称的兼容导出
_open_cached_image_fd = workbench_ops.open_cached_image_fd
_parse_json_list = workbench_ops.parse_json_list
_probe_cached_image_mime = workbench_ops.probe_cached_image_mime
_sanitize_public_url = workbench_ops.sanitize_public_url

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

_IDX_RE = re.compile(r"^[0-9]{1,4}$")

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
            return workbench_ops.cue_view(
                cfg,
                conn,
                profile,
                platform,
                note_id,
                image_url_builder=lambda p, nid, i: f"/img/{p}/{nid}/{i}?t={token}",
            )

        def _api_observe(
            self, conn: sqlite3.Connection, payload: dict[str, Any]
        ) -> dict[str, Any]:
            profile = self._resolve_profile(payload)
            return workbench_ops.record_observation_op(cfg, conn, profile, payload)

        def _api_delivery_posted(
            self, conn: sqlite3.Connection, payload: dict[str, Any]
        ) -> dict[str, Any]:
            return workbench_ops.mark_delivery_posted_op(conn, payload)

        def _api_delivery_check(
            self, conn: sqlite3.Connection, payload: dict[str, Any]
        ) -> dict[str, Any]:
            return workbench_ops.record_visibility_check_op(conn, payload)

        def _api_import(
            self, conn: sqlite3.Connection, payload: dict[str, Any]
        ) -> dict[str, Any]:
            profile = self._resolve_profile(payload)
            return workbench_ops.import_cue_op(
                conn, profile, payload, source_keyword="手工导入"
            )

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
