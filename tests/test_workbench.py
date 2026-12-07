"""Slice 3 端到端测试：本机旁观工作台后端安全边界、阶段 1 纯净防线、零构建前端与业务闭环。"""

from __future__ import annotations

import concurrent.futures
import contextlib
import http.client
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from comment_section_cuecraft import config, db, workbench
from comment_section_cuecraft.models import CueImage, KeywordProfile, NoteAccess, Observation

# 最小合法 1x1 GIF 字节（动态写入 tmp_path，仓库内不存放任何图片文件）
TINY_GIF_BYTES = (
    b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!"
    b"\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00"
    b"\x00\x02\x02D\x01\x00;"
)


def _make_test_config(tmp_path: Path) -> config.Config:
    data_dir = tmp_path / "cuecraft-data"
    skills_dir = data_dir / "skills"
    profiles = {
        "kaobian": KeywordProfile(
            name="考编答疑",
            slug="kaobian",
            description="阶段 1 旁观学习分组",
            platform="xiaohongshu",
            mode="observe",
            account_label="main",
            keywords=("事业编怎么选", "应届考编"),
            skip_reasons=("机构软广", "已被答透", "非求助帖"),
        ),
        "liuxue-zexiao": KeywordProfile(
            name="留学择校",
            slug="liuxue-zexiao",
            description="同主号第二个旁观分组",
            platform="xiaohongshu",
            mode="observe",
            account_label="main",
            keywords=("选校求助",),
        ),
        "other-account": KeywordProfile(
            name="独立账号分组",
            slug="other-account",
            description="不同主号分组不应被标为 handled_elsewhere",
            platform="xiaohongshu",
            mode="observe",
            account_label="second_main",
            keywords=("职场转型",),
        ),
        "bailing-ai": KeywordProfile(
            name="白领AI教培",
            slug="bailing-ai",
            description="阶段 2 辅助起草分组",
            platform="xiaohongshu",
            mode="assist",
            account_label="main",
            keywords=("AI工具学习",),
        ),
    }
    return config.Config(
        data_dir=data_dir,
        skills_dir=skills_dir,
        profiles=profiles,
    )


@contextlib.contextmanager
def _running_workbench(
    cfg: config.Config,
    *,
    draft_callback: Any = None,
) -> Iterator[tuple[workbench.WorkbenchServer, str, int]]:
    srv = workbench.make_server(cfg, port=0, draft_callback=draft_callback)
    assert isinstance(srv, workbench.WorkbenchServer)
    port = int(srv.server_address[1])
    base_url = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield srv, base_url, port
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3.0)


def _http_call(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return int(resp.status), hdrs, resp.read()
    except urllib.error.HTTPError as err:
        hdrs = {k.lower(): v for k, v in err.headers.items()}
        payload = err.read()
        err.close()
        return int(err.code), hdrs, payload


def _api_post(
    base_url: str,
    token: str | None,
    route: str,
    payload: dict[str, Any],
    *,
    extra_headers: dict[str, str] | None = None,
    include_origin: bool = True,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    hdrs: dict[str, str] = {"Content-Type": "application/json"}
    if include_origin:
        hdrs["Origin"] = base_url
    if token is not None:
        hdrs["X-Cuecraft-Token"] = token
    if extra_headers:
        hdrs.update(extra_headers)
    status, resp_headers, raw = _http_call(
        f"{base_url}{route}",
        method="POST",
        headers=hdrs,
        body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
    )
    parsed = json.loads(raw.decode("utf-8")) if raw else {}
    return status, resp_headers, parsed


def _raw_get(port: int, path: str, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
    """用底层 HTTPConnection 原样发送未折叠路径（防止客户端自动消除 ..）。"""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        return int(resp.status), hdrs, data
    finally:
        conn.close()


def test_host_rebinding_protection_on_all_routes(tmp_path: Path) -> None:
    cfg = _make_test_config(tmp_path)
    with _running_workbench(cfg) as (srv, base_url, port):
        bad_hosts = [
            "evil.example",
            f"evil.example:{port}",
            "127.0.0.1",
            "127.0.0.1:9",
            "localhost",
        ]
        for bad_host in bad_hosts:
            for get_path in (
                "/",
                "/index.html",
                "/app.js",
                f"/img/xiaohongshu/690000000000000000000001/0?t={srv.token}",
            ):
                status, _, _ = _raw_get(port, get_path, {"Host": bad_host})
                assert status == 403, f"GET {get_path} with Host={bad_host} should be 403"

            p_status, _, _ = _api_post(
                base_url,
                srv.token,
                "/api/meta",
                {},
                extra_headers={"Host": bad_host},
            )
            assert p_status == 403, f"POST /api/meta with Host={bad_host} should be 403"

        # 合法的 127.0.0.1:<port> 与 localhost:<port> 均放行
        for valid_host in (f"127.0.0.1:{port}", f"localhost:{port}"):
            st_get, _, _ = _raw_get(port, "/", {"Host": valid_host})
            assert st_get == 200
            st_post, _, data = _api_post(
                base_url,
                srv.token,
                "/api/meta",
                {},
                extra_headers={"Host": valid_host, "Origin": f"http://{valid_host}"},
            )
            assert st_post == 200
            assert len(data["profiles"]) == 4


def test_token_origin_and_body_size_guards(tmp_path: Path) -> None:
    cfg = _make_test_config(tmp_path)
    with _running_workbench(cfg) as (srv, base_url, port):
        # 缺 token -> 403
        st_missing, _, _ = _api_post(base_url, None, "/api/meta", {})
        assert st_missing == 403

        # 错 token -> 403
        st_wrong, _, _ = _api_post(base_url, "wrong-token-value", "/api/meta", {})
        assert st_wrong == 403

        # 缺 Origin -> 403
        st_no_origin, _, _ = _api_post(
            base_url,
            srv.token,
            "/api/meta",
            {},
            include_origin=False,
        )
        assert st_no_origin == 403

        # 跨站或不同主机名 Origin（含 127.0.0.1 vs localhost 跨源） -> 403
        for bad_origin in (
            "https://evil.example",
            "http://evil.example",
            "null",
            "http://127.0.0.1:1",
            f"https://127.0.0.1:{port}",
            f"http://localhost:{port}",
        ):
            st_origin, _, _ = _api_post(
                base_url,
                srv.token,
                "/api/meta",
                {},
                extra_headers={"Origin": bad_origin},
            )
            assert st_origin == 403, f"Origin={bad_origin} must be rejected"

        # 同源 Origin -> 200 且响应带完整安全头
        st_ok, hdrs, _ = _api_post(
            base_url,
            srv.token,
            "/api/meta",
            {},
            extra_headers={"Origin": f"http://127.0.0.1:{port}"},
        )
        assert st_ok == 200
        assert hdrs["cache-control"] == "no-store"
        assert hdrs["x-content-type-options"] == "nosniff"
        assert hdrs["referrer-policy"] == "no-referrer"
        assert hdrs["x-frame-options"] == "DENY"

        # 超出 256KB 请求体 -> 413
        huge_body = json.dumps({"padding": "x" * (260 * 1024)}).encode("utf-8")
        st_huge, _, _ = _http_call(
            f"{base_url}/api/meta",
            method="POST",
            headers={
                "Origin": base_url,
                "Content-Type": "application/json",
                "X-Cuecraft-Token": srv.token,
            },
            body=huge_body,
        )
        assert st_huge == 413


def test_image_endpoint_security_corp_sec_fetch_site_and_traversal(tmp_path: Path) -> None:
    cfg = _make_test_config(tmp_path)
    note_id = "6900000000000000000000aa"
    img_dir = cfg.images_dir / "xiaohongshu" / note_id
    img_dir.mkdir(parents=True, exist_ok=True)
    (img_dir / "0.gif").write_bytes(TINY_GIF_BYTES)

    secret_outside = tmp_path / "outside_secret.gif"
    secret_outside.write_bytes(TINY_GIF_BYTES)
    # 即使目录下出现指向外部的软链也必须拒绝读取
    (img_dir / "1.gif").symlink_to(secret_outside)

    with _running_workbench(cfg) as (srv, base_url, port):
        valid_path = f"/img/xiaohongshu/{note_id}/0?t={srv.token}"

        # 正常请求返回 200 + CORP: same-origin + 准确字节
        st_ok, hdrs, data = _http_call(f"{base_url}{valid_path}")
        assert st_ok == 200
        assert data == TINY_GIF_BYTES
        assert hdrs["content-type"] == "image/gif"
        assert hdrs["cross-origin-resource-policy"] == "same-origin"
        assert hdrs["x-content-type-options"] == "nosniff"

        # Sec-Fetch-Site: same-origin 与 none 放行
        for allowed_site in ("same-origin", "none"):
            st_allowed, _, _ = _http_call(
                f"{base_url}{valid_path}",
                headers={"Sec-Fetch-Site": allowed_site},
            )
            assert st_allowed == 200

        # Sec-Fetch-Site: cross-site / same-site 拒绝（403）
        for blocked_site in ("cross-site", "same-site"):
            st_blocked, bhdrs, _ = _http_call(
                f"{base_url}{valid_path}",
                headers={"Sec-Fetch-Site": blocked_site},
            )
            assert st_blocked == 403
            assert bhdrs["cross-origin-resource-policy"] == "same-origin"

        # 缺 token / 错 token -> 403
        st_no_tok, _, _ = _http_call(f"{base_url}/img/xiaohongshu/{note_id}/0")
        assert st_no_tok == 403
        st_bad_tok, _, _ = _http_call(f"{base_url}/img/xiaohongshu/{note_id}/0?t=bad")
        assert st_bad_tok == 403

        # 各种路径穿越与非法参数全拒绝（403）
        traversal_paths = [
            f"/img/xiaohongshu/../{note_id}/0?t={srv.token}",
            f"/img/xiaohongshu/..%2f..%2foutside/0?t={srv.token}",
            f"/img/xiaohongshu/%2e%2e/0?t={srv.token}",
            f"/img/../../outside_secret/0?t={srv.token}",
            f"/img/unknown_plat/{note_id}/0?t={srv.token}",
            f"/img/xiaohongshu/bad.note.id/0?t={srv.token}",
            f"/img/xiaohongshu/{note_id}/-1?t={srv.token}",
            f"/img/xiaohongshu/{note_id}/0.gif?t={srv.token}",
        ]
        for bad_path in traversal_paths:
            st_trav, _, _ = _raw_get(port, bad_path, {"Host": f"127.0.0.1:{port}"})
            assert st_trav == 403, f"Traversal path {bad_path} must return 403"

        # 软链越界文件不予返回
        st_symlink, _, _ = _http_call(f"{base_url}/img/xiaohongshu/{note_id}/1?t={srv.token}")
        assert st_symlink == 404


def test_csp_no_inline_script_and_no_innerhtml_in_frontend(tmp_path: Path) -> None:
    cfg = _make_test_config(tmp_path)
    with _running_workbench(cfg) as (srv, base_url, _port):
        st_html, html_hdrs, raw_html = _http_call(f"{base_url}/")
        assert st_html == 200
        csp = html_hdrs.get("content-security-policy", "")
        for directive in (
            "default-src 'self'",
            "script-src 'self'",
            "style-src 'self' 'unsafe-inline'",
            "img-src 'self' blob:",
            "connect-src 'self'",
            "frame-ancestors 'none'",
            "base-uri 'none'",
            "form-action 'none'",
        ):
            assert directive in csp

        html_text = raw_html.decode("utf-8")
        assert f'<meta name="cuecraft-token" content="{srv.token}">' in html_text

        # 页面只能引用外部脚本，严禁任何内联 <script> 内容或内联 on*= 事件属性
        scripts = re.findall(r"<script\b([^>]*)>(.*?)</script>", html_text, flags=re.I | re.S)
        assert len(scripts) == 1
        attrs, inline_body = scripts[0]
        assert 'src="/app.js"' in attrs
        assert inline_body.strip() == ""
        assert re.search(r"\son[a-z]+\s*=", html_text, flags=re.I) is None

        st_js, js_hdrs, raw_js = _http_call(f"{base_url}/app.js")
        assert st_js == 200
        assert "application/javascript" in js_hdrs.get("content-type", "")
        js_text = raw_js.decode("utf-8")

        # 严禁 innerHTML / outerHTML / insertAdjacentHTML
        assert "innerHTML" not in js_text
        assert "outerHTML" not in js_text
        assert "insertAdjacentHTML" not in js_text
        assert "noopener,noreferrer" in js_text
        assert 'execCommand("copy")' in js_text


def test_phase1_observe_purity_and_phase2_assist_draft_guards(tmp_path: Path) -> None:
    cfg = _make_test_config(tmp_path)
    callback_calls: list[tuple[str, str, str]] = []

    def fake_drafter(profile_key: str, platform: str, note_id: str) -> dict[str, Any]:
        callback_calls.append((profile_key, platform, note_id))
        return {
            "draft_text": "建议先梳理每周可投入的小时数，再决定选哪个模块切入。",
            "model": "mock-drafter-v1",
            "prompt_hash": "ph_001",
        }

    with _running_workbench(cfg, draft_callback=fake_drafter) as (srv, base_url, _port):
        # 1. 在 observe 分组导入一条帖子
        st_imp, _, imp_obs = _api_post(
            base_url,
            srv.token,
            "/api/import",
            {
                "profile_key": "kaobian",
                "title": "应届生考事业编还是国企？",
                "body": "秋招拿了保底但想冲事业编。",
            },
        )
        assert st_imp == 200

        # observe 模式下请求 /api/draft 必须返回 403
        st_draft_obs, _, _ = _api_post(
            base_url,
            srv.token,
            "/api/draft",
            {
                "profile_key": "kaobian",
                "platform": imp_obs["platform"],
                "note_id": imp_obs["note_id"],
            },
        )
        assert st_draft_obs == 403

        # observe 模式下提交观察若夹带 draft_id 或 draft_visible=True 必须返回 403
        st_obs_with_id, _, _ = _api_post(
            base_url,
            srv.token,
            "/api/observe",
            {
                "profile_key": "kaobian",
                "platform": imp_obs["platform"],
                "note_id": imp_obs["note_id"],
                "action": "reply",
                "phase": "assist",  # 恶意伪造 phase 也不能绕过服务端分组配置
                "client_action_id": "forbid-draft-1",
                "human_reply": "先保底签约再备考不冲突。",
                "draft_id": 1,
            },
        )
        assert st_obs_with_id == 403

        st_obs_visible, _, _ = _api_post(
            base_url,
            srv.token,
            "/api/observe",
            {
                "profile_key": "kaobian",
                "platform": imp_obs["platform"],
                "note_id": imp_obs["note_id"],
                "action": "reply",
                "client_action_id": "forbid-draft-2",
                "human_reply": "先保底签约再备考不冲突。",
                "draft_visible": True,
            },
        )
        assert st_obs_visible == 403

        # 2. 在 assist 分组导入一条帖子，但尚无 applied Skill 时 /api/draft 必须返回 403
        st_imp2, _, imp_assist = _api_post(
            base_url,
            srv.token,
            "/api/import",
            {
                "profile_key": "bailing-ai",
                "title": "转行做 AI 应用从哪学起？",
                "body": "平时做运营，想学自动化工作流。",
            },
        )
        assert st_imp2 == 200

        st_no_skill, _, _ = _api_post(
            base_url,
            srv.token,
            "/api/draft",
            {
                "profile_key": "bailing-ai",
                "platform": imp_assist["platform"],
                "note_id": imp_assist["note_id"],
            },
        )
        assert st_no_skill == 403

        # 写入 proposed 版本仍不足以放行，必须 applied 才放行
        with contextlib.closing(db.connect(cfg.db_path)) as conn:
            db.create_skill_version(
                conn,
                profile_key="bailing-ai",
                slug="bailing-ai",
                kind="cold_start",
                status="proposed",
            )
        st_proposed_only, _, _ = _api_post(
            base_url,
            srv.token,
            "/api/draft",
            {
                "profile_key": "bailing-ai",
                "platform": imp_assist["platform"],
                "note_id": imp_assist["note_id"],
            },
        )
        assert st_proposed_only == 403

        # 应用一版 Skill 后，/api/draft 成功调用回调并落库
        with contextlib.closing(db.connect(cfg.db_path)) as conn:
            skill_ver_id = db.create_skill_version(
                conn,
                profile_key="bailing-ai",
                slug="bailing-ai",
                kind="cold_start",
                status="applied",
            )
            # 同时往 observe 分组塞一条底层草稿记录，验证 /api/cue 在 observe 模式下绝不暴露草稿
            db.save_draft(
                conn,
                profile_key="kaobian",
                platform=imp_obs["platform"],
                note_id=imp_obs["note_id"],
                skill_version_id=skill_ver_id,
                model="should-hide",
                prompt_hash="ph",
                draft_text="这段草稿在阶段1绝不能返回给前端",
            )

        _, _, obs_detail = _api_post(
            base_url,
            srv.token,
            "/api/cue",
            {
                "profile_key": "kaobian",
                "platform": imp_obs["platform"],
                "note_id": imp_obs["note_id"],
            },
        )
        assert obs_detail["mode"] == "observe"
        assert obs_detail["draft"] is None

        st_draft_ok, _, draft_res = _api_post(
            base_url,
            srv.token,
            "/api/draft",
            {
                "profile_key": "bailing-ai",
                "platform": imp_assist["platform"],
                "note_id": imp_assist["note_id"],
            },
        )
        assert st_draft_ok == 200
        assert draft_res["cached"] is False
        draft_id = draft_res["draft"]["draft_id"]
        assert len(callback_calls) == 1

        # 再次调用 /api/draft 直接命中已有 ready 草稿，不重复消耗 LLM
        st_draft_cached, _, draft_res2 = _api_post(
            base_url,
            srv.token,
            "/api/draft",
            {
                "profile_key": "bailing-ai",
                "platform": imp_assist["platform"],
                "note_id": imp_assist["note_id"],
            },
        )
        assert st_draft_cached == 200
        assert draft_res2["cached"] is True
        assert len(callback_calls) == 1

        # assist 模式下 /api/cue 返回草稿，且 /api/observe 可关联 draft_id 与 draft_visible=True
        _, _, assist_detail = _api_post(
            base_url,
            srv.token,
            "/api/cue",
            {
                "profile_key": "bailing-ai",
                "platform": imp_assist["platform"],
                "note_id": imp_assist["note_id"],
            },
        )
        assert assist_detail["mode"] == "assist"
        assert assist_detail["draft"]["draft_id"] == draft_id

        st_assist_obs, _, assist_obs_res = _api_post(
            base_url,
            srv.token,
            "/api/observe",
            {
                "profile_key": "bailing-ai",
                "platform": imp_assist["platform"],
                "note_id": imp_assist["note_id"],
                "action": "reply",
                "client_action_id": "assist-reply-01",
                "draft_id": draft_id,
                "draft_visible": True,
                "human_reply": (
                    "建议先把手头每周重复做的表格报告梳理成流程图，再用现成节点工具试跑。"
                ),
            },
        )
        assert st_assist_obs == 200
        assert assist_obs_res["status"] == "handed_off"

    # 未挂载 draft_callback 且尚无现成草稿时返回 501 提示命令行 cuecraft draft
    with _running_workbench(cfg, draft_callback=None) as (srv2, base_url2, _):
        _, _, imp_assist2 = _api_post(
            base_url2,
            srv2.token,
            "/api/import",
            {
                "profile_key": "bailing-ai",
                "title": "第二条待起草帖子",
            },
        )
        st_501, _, body_501 = _api_post(
            base_url2,
            srv2.token,
            "/api/draft",
            {
                "profile_key": "bailing-ai",
                "platform": imp_assist2["platform"],
                "note_id": imp_assist2["note_id"],
            },
        )
        assert st_501 == 501
        assert "cuecraft draft" in body_501["error"]


def test_full_end_to_end_business_loop(tmp_path: Path) -> None:
    cfg = _make_test_config(tmp_path)
    xhs_note_id = "6900000000000000000000f1"

    with _running_workbench(cfg) as (srv, base_url, _port):
        # 1. 手工导入小红书帖子（识别 24 位 hex note_id，且剥离 URL 中夹带的小号临时凭证）
        st_imp, _, imp_xhs = _api_post(
            base_url,
            srv.token,
            "/api/import",
            {
                "profile_key": "kaobian",
                "title": "异地乡镇事业编和本地合同制怎么选？",
                "body": "两边都快到签约截止日了，很纠结。",
                "url": f"https://www.xiaohongshu.com/explore/{xhs_note_id}?xsec_token=tok_small&xsec_source=pc",
                "author_name": "纠结的应届生",
                "image_texts": ["图1：异地编通勤两小时 vs 本地无编离家近", "图2：薪资待遇对比表"],
                "comments": ["先看异地编有没有最低服务年限！"],
            },
        )
        assert st_imp == 200
        assert imp_xhs == {
            "platform": "xiaohongshu",
            "note_id": xhs_note_id,
            "is_new": True,
        }

        # 手工导入一条无链接纯文本帖子 -> platform="manual", note_id="m_..."
        st_manual, _, imp_manual = _api_post(
            base_url,
            srv.token,
            "/api/import",
            {
                "profile_key": "kaobian",
                "title": "纯文本求助帖",
                "body": "想问问试用期转正考核注意什么",
            },
        )
        assert st_manual == 200
        assert imp_manual["platform"] == "manual"
        assert imp_manual["note_id"].startswith("m_")
        assert imp_manual["is_new"] is True

        # 模拟小号落库临时凭证 + 首图缓存成功（故意在库内路径字段写脏值，验证服务端不信任库路径）
        cached_dir = cfg.images_dir / "xiaohongshu" / xhs_note_id
        cached_dir.mkdir(parents=True, exist_ok=True)
        (cached_dir / "0.gif").write_bytes(TINY_GIF_BYTES)

        with contextlib.closing(db.connect(cfg.db_path)) as conn:
            db.save_access(
                conn,
                "xiaohongshu",
                xhs_note_id,
                NoteAccess("SMALL_TOK", "pc_search", 1796550000),
            )
            db.save_images(
                conn,
                "xiaohongshu",
                xhs_note_id,
                [
                    CueImage(
                        idx=0,
                        url="https://sns-webpic-qc.xhscdn.com/0.gif",
                        local_relpath="../../../etc/passwd",
                        mime="image/gif",
                        fetch_status="ok",
                        ocr_text="图1：异地编通勤两小时 vs 本地无编离家近",
                        ocr_status="ok",
                    ),
                    CueImage(
                        idx=1,
                        url="https://sns-webpic-qc.xhscdn.com/1.gif",
                        fetch_status="pending",
                        ocr_text="图2：薪资待遇对比表",
                        ocr_status="ok",
                    ),
                ],
            )
            # 同一帖同时进入同主号分组 liuxue-zexiao 与异主号分组 other-account
            db.enqueue(conn, "liuxue-zexiao", "xiaohongshu", xhs_note_id, source_keyword="对比")
            db.enqueue(conn, "other-account", "xiaohongshu", xhs_note_id, source_keyword="职场")

        # 2. POST /api/queue 列表、OCR 关键词检索与各状态计数
        st_q, _, q_data = _api_post(
            base_url,
            srv.token,
            "/api/queue",
            {"profile_key": "kaobian", "status": "new", "search": "通勤两小时"},
        )
        assert st_q == 200
        assert len(q_data["items"]) == 1
        assert q_data["items"][0]["note_id"] == xhs_note_id
        assert q_data["counts"]["new"] == 2
        assert q_data["counts"]["all"] == 2
        assert "SMALL_TOK" not in json.dumps(q_data, ensure_ascii=False)
        assert "xsec_token" not in json.dumps(q_data, ensure_ascii=False)

        # 3. POST /api/cue 详情核验：不泄露小号 token、仅本地真实存在图片返回 local_url
        st_cue, _, detail = _api_post(
            base_url,
            srv.token,
            "/api/cue",
            {
                "profile_key": "kaobian",
                "platform": "xiaohongshu",
                "note_id": xhs_note_id,
            },
        )
        assert st_cue == 200
        raw_detail_str = json.dumps(detail, ensure_ascii=False)
        assert "SMALL_TOK" not in raw_detail_str
        assert "tok_small" not in raw_detail_str
        assert "xsec_token" not in raw_detail_str
        assert detail["cue"]["url"] == f"https://www.xiaohongshu.com/explore/{xhs_note_id}"
        assert detail["mode"] == "observe"
        assert detail["draft"] is None
        assert len(detail["comments"]) == 1
        assert detail["images"][0]["local_url"] == f"/img/xiaohongshu/{xhs_note_id}/0?t={srv.token}"
        assert detail["images"][0]["ocr_text"] == "图1：异地编通勤两小时 vs 本地无编离家近"
        assert detail["images"][1]["local_url"] is None
        assert detail["images"][1]["ocr_text"] == "图2：薪资待遇对比表"

        # 4. POST /api/observe：并发重复 client_action_id 幂等 & 同主号跨分组自动 handled_elsewhere
        obs_payload = {
            "profile_key": "kaobian",
            "platform": "xiaohongshu",
            "note_id": xhs_note_id,
            "action": "reply",
            "client_action_id": "idem-action-001",
            "human_reply": (
                "优先核实异地乡镇编是否有5年最低服务期条款，若锁死5年且通勤两小时，慎重签。"
            ),
            "human_note": "先抓服务期硬约束",
        }
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futures = [
                pool.submit(_api_post, base_url, srv.token, "/api/observe", obs_payload)
                for _ in range(4)
            ]
            results = [f.result() for f in futures]

        for st_code, _, res_body in results:
            assert st_code == 200
            assert res_body["status"] == "handed_off"
        obs_ids = {r[2]["obs_id"] for r in results}
        delivery_ids = {r[2]["delivery_id"] for r in results}
        assert len(obs_ids) == 1
        assert len(delivery_ids) == 1
        delivery_id = next(iter(delivery_ids))
        assert isinstance(delivery_id, int)

        # 验证同主号分组 liuxue-zexiao 自动变为 handled_elsewhere，而异主号分组仍保持 new
        _, _, q_sibling = _api_post(
            base_url,
            srv.token,
            "/api/queue",
            {"profile_key": "liuxue-zexiao", "status": "handled_elsewhere"},
        )
        assert [x["note_id"] for x in q_sibling["items"]] == [xhs_note_id]

        _, _, q_other_acc = _api_post(
            base_url,
            srv.token,
            "/api/queue",
            {"profile_key": "other-account", "status": "new"},
        )
        assert [x["note_id"] for x in q_other_acc["items"]] == [xhs_note_id]

        # 第二条纯手工帖执行 skip 闭环
        st_skip, _, skip_res = _api_post(
            base_url,
            srv.token,
            "/api/observe",
            {
                "profile_key": "kaobian",
                "platform": imp_manual["platform"],
                "note_id": imp_manual["note_id"],
                "action": "skip",
                "client_action_id": "skip-action-001",
                "skip_reason": "非求助帖",
            },
        )
        assert st_skip == 200
        assert skip_res["status"] == "skipped"
        assert skip_res["delivery_id"] is None

        # 5. POST /api/delivery/posted：补充 App 实际发出的定稿文字
        final_posted = "先查清异地乡镇编有没有5年服务期限制，锁死服务期加每天往返4小时很容易耗垮。"
        st_posted, _, posted_res = _api_post(
            base_url,
            srv.token,
            "/api/delivery/posted",
            {
                "delivery_id": delivery_id,
                "posted_text": final_posted,
                "posted_comment_id": "xhs_cmt_88",
            },
        )
        assert st_posted == 200
        assert posted_res["status"] == "posted"
        assert posted_res["delivery"]["posted_text"] == final_posted

        # 6. POST /api/delivery/check：只追加抽检历史并同步更新可见状态
        st_chk1, _, chk1 = _api_post(
            base_url,
            srv.token,
            "/api/delivery/check",
            {
                "delivery_id": delivery_id,
                "result": "not_found",
                "checker": "manual",
                "note": "刚发完无痕刷新暂未刷出",
            },
        )
        assert st_chk1 == 200
        assert chk1["status"] == "not_visible"

        st_chk2, _, chk2 = _api_post(
            base_url,
            srv.token,
            "/api/delivery/check",
            {
                "delivery_id": delivery_id,
                "result": "visible",
                "checker": "manual",
                "matched_comment_id": "xhs_cmt_88",
                "note": "两分钟后再看已公开显示在热评第二条",
            },
        )
        assert st_chk2 == 200
        assert chk2["status"] == "publicly_verified"

        # 再次拉详情与 meta 核对完整闭环状态
        _, _, final_detail = _api_post(
            base_url,
            srv.token,
            "/api/cue",
            {
                "profile_key": "kaobian",
                "platform": "xiaohongshu",
                "note_id": xhs_note_id,
            },
        )
        assert len(final_detail["deliveries"]) == 1
        deliv = final_detail["deliveries"][0]
        assert deliv["status"] == "publicly_verified"
        assert deliv["posted_text"] == final_posted
        assert [c["result"] for c in deliv["checks"]] == ["visible", "not_found"]

        _, _, final_meta = _api_post(base_url, srv.token, "/api/meta", {})
        assert final_meta["summary"]["cues"] == 2
        assert final_meta["summary"]["replies"] == 1
        assert final_meta["summary"]["skips"] == 1

        # 蒸馏样本优先采用实际发出的 posted_text
        with contextlib.closing(db.connect(cfg.db_path)) as conn:
            samples = db.training_samples(conn, "kaobian")
            reply_samples = [s for s in samples if s.action == "reply"]
            assert len(reply_samples) == 1
            assert reply_samples[0].human_reply == final_posted


def test_observe_hides_historical_draft_metadata_and_handles_409_400_503_and_image_toctou(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _make_test_config(tmp_path)
    # 设定较小的 max_bytes 以便验证图片服务端点对超大文件与非普通文件的 fstat 拦截
    small_img_cfg = config.Config(
        data_dir=cfg.data_dir,
        skills_dir=cfg.skills_dir,
        images=config.Images(max_per_note=3, max_bytes=1024),
        profiles=cfg.profiles,
    )

    with _running_workbench(small_img_cfg) as (srv, base_url, _port):
        # 1. /api/import 统一委托给 manual.import_manual_cue：
        #    无关域名绝不误判为小红书，纯小红书链接空壳 content_fetched_at 为 NULL
        fake_xhs_id = "6900000000000000000000c1"
        st_fake, _, imp_fake = _api_post(
            base_url,
            srv.token,
            "/api/import",
            {
                "profile_key": "kaobian",
                "url": f"https://example.com/explore/{fake_xhs_id}",
                "title": "外站伪装小红书路径",
            },
        )
        assert st_fake == 200
        assert imp_fake["platform"] == "manual"
        assert imp_fake["note_id"].startswith("m_")

        shell_id = "6900000000000000000000c2"
        st_shell, _, imp_shell = _api_post(
            base_url,
            srv.token,
            "/api/import",
            {
                "profile_key": "kaobian",
                "url": f"https://www.xiaohongshu.com/explore/{shell_id}?xsec_token=TK_SHELL",
            },
        )
        assert st_shell == 200
        assert imp_shell == {"platform": "xiaohongshu", "note_id": shell_id, "is_new": True}

        with contextlib.closing(db.connect(small_img_cfg.db_path)) as conn:
            row = conn.execute(
                "SELECT content_fetched_at FROM cues WHERE platform='xiaohongshu' AND note_id=?",
                (shell_id,),
            ).fetchone()
            assert row is not None and row["content_fetched_at"] is None

            # 构造一条历史 assist 观察记录（含 draft_id 与 draft_visible=1），再以 observe 模式读取
            ver_id = db.create_skill_version(
                conn,
                profile_key="kaobian",
                slug="kaobian",
                kind="cold_start",
                status="applied",
            )
            hist_draft_id = db.save_draft(
                conn,
                profile_key="kaobian",
                platform="xiaohongshu",
                note_id=shell_id,
                skill_version_id=ver_id,
                model="hist-m",
                prompt_hash="ph",
                draft_text="历史阶段2草稿绝不可泄露",
            )
            hist_obs_id = db.record_observation(
                conn,
                Observation(
                    profile_key="kaobian",
                    platform="xiaohongshu",
                    note_id=shell_id,
                    action="reply",
                    phase="assist",
                    client_action_id="hist-assist-obs-1",
                    draft_id=hist_draft_id,
                    draft_visible=True,
                    human_reply="第一次人工定稿",
                    account_label="main",
                ),
            )

        # 2. observe 分组 /api/cue：显式包含 profile_key，且历史 observations 草稿字段脱敏
        st_cue, _, cue_detail = _api_post(
            base_url,
            srv.token,
            "/api/cue",
            {"profile_key": "kaobian", "platform": "xiaohongshu", "note_id": shell_id},
        )
        assert st_cue == 200
        assert cue_detail["profile_key"] == "kaobian"
        assert cue_detail["mode"] == "observe"
        assert cue_detail["draft"] is None
        assert len(cue_detail["observations"]) == 1
        assert cue_detail["observations"][0]["obs_id"] == hist_obs_id
        assert cue_detail["observations"][0]["draft_id"] is None
        assert cue_detail["observations"][0]["draft_visible"] == 0

        # 3. 并发冲突 409：过期/缺失 supersedes_obs_id、同主号跨组重复交接、client_action_id 冲突
        st_409_stale, _, err_stale = _api_post(
            base_url,
            srv.token,
            "/api/observe",
            {
                "profile_key": "kaobian",
                "platform": "xiaohongshu",
                "note_id": shell_id,
                "action": "reply",
                "client_action_id": "stale-attempt-1",
                "human_reply": "未带 supersedes_obs_id 的并发覆盖",
            },
        )
        assert st_409_stale == 409
        assert "观察记录" in err_stale["error"] or "刷新" in err_stale["error"]

        # 晚导入同主号另一分组 liuxue-zexiao：自动标为 handled_elsewhere，且再次回复返回 409
        st_imp_sib, _, _ = _api_post(
            base_url,
            srv.token,
            "/api/import",
            {
                "profile_key": "liuxue-zexiao",
                "url": f"https://www.xiaohongshu.com/explore/{shell_id}",
                "title": "晚入队同主号帖",
            },
        )
        assert st_imp_sib == 200
        _, _, sib_detail = _api_post(
            base_url,
            srv.token,
            "/api/cue",
            {"profile_key": "liuxue-zexiao", "platform": "xiaohongshu", "note_id": shell_id},
        )
        assert sib_detail["profile_key"] == "liuxue-zexiao"
        assert sib_detail["cue"]["status"] == "handled_elsewhere"

        st_409_sib, _, err_sib = _api_post(
            base_url,
            srv.token,
            "/api/observe",
            {
                "profile_key": "liuxue-zexiao",
                "platform": "xiaohongshu",
                "note_id": shell_id,
                "action": "reply",
                "client_action_id": "sib-dup-reply",
                "human_reply": "试图在同主号另一分组重复回复",
            },
        )
        assert st_409_sib == 409
        assert "其他分组" in err_sib["error"] or "重复" in err_sib["error"]

        # 4. 超大整型 OverflowError -> 400 Bad Request
        st_overflow, _, err_overflow = _api_post(
            base_url,
            srv.token,
            "/api/delivery/posted",
            {"delivery_id": 10**30, "posted_text": "超大整数测试"},
        )
        assert st_overflow == 400
        assert "范围" in err_overflow["error"]

        # 5. 图片端点 O_NOFOLLOW + fstat：拒绝超 max_bytes 文件与非普通文件（FIFO 管道不阻塞）
        note_img_dir = small_img_cfg.images_dir / "xiaohongshu" / shell_id
        note_img_dir.mkdir(parents=True, exist_ok=True)
        (note_img_dir / "0.gif").write_bytes(TINY_GIF_BYTES)
        (note_img_dir / "1.gif").write_bytes(TINY_GIF_BYTES + b"x" * 2048)  # > 1024 max_bytes
        if hasattr(os, "mkfifo"):
            os.mkfifo(note_img_dir / "2.gif")

        st_img_ok, _, body_ok = _http_call(
            f"{base_url}/img/xiaohongshu/{shell_id}/0?t={srv.token}"
        )
        assert st_img_ok == 200 and body_ok == TINY_GIF_BYTES

        st_img_big, _, _ = _http_call(
            f"{base_url}/img/xiaohongshu/{shell_id}/1?t={srv.token}"
        )
        assert st_img_big == 404

        if hasattr(os, "mkfifo"):
            st_img_fifo, _, _ = _http_call(
                f"{base_url}/img/xiaohongshu/{shell_id}/2?t={srv.token}"
            )
            assert st_img_fifo == 404

        # 6. sqlite3.OperationalError 锁争用 -> 503 Service Unavailable
        def _locked_connect(_path: Path) -> sqlite3.Connection:
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(db, "connect", _locked_connect)
        st_503, _, err_503 = _api_post(base_url, srv.token, "/api/meta", {})
        assert st_503 == 503
        assert "繁忙" in err_503["error"] or "locked" in err_503["error"]


def _find_js_runtime() -> tuple[str, str]:
    """查找本机可用的真实 JS 引擎（优先 node，其次 macOS 内置 JavaScriptCore jsc）。"""
    node_bin = shutil.which("node")
    if node_bin:
        return node_bin, "node"

    candidates: list[Path] = []
    nvm_dir = Path.home() / ".nvm" / "versions" / "node"
    if nvm_dir.is_dir():
        candidates.extend(sorted(nvm_dir.glob("*/bin/node"), reverse=True))
    candidates.extend(
        [
            Path("/opt/homebrew/bin/node"),
            Path("/usr/local/bin/node"),
        ]
    )
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand), "node"

    jsc_paths = [
        shutil.which("jsc"),
        "/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc",
    ]
    for jp in jsc_paths:
        if jp and Path(jp).is_file() and os.access(jp, os.X_OK):
            return str(jp), "jsc"

    pytest.skip("本机未找到 node 或 JavaScriptCore (jsc) 运行时")


def test_app_js_out_of_order_assist_to_observe_never_leaks_draft_or_cross_submits(
    tmp_path: Path,
) -> None:
    """实际执行 ui/app.js，模拟 assist 先发、切 observe、observe 先回、旧 assist 后回。"""
    js_bin, runtime_kind = _find_js_runtime()
    app_js_path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "comment_section_cuecraft"
        / "ui"
        / "app.js"
    )
    app_js_source = app_js_path.read_text(encoding="utf-8")

    harness_js = r"""
"use strict";

const emit = (typeof console !== "undefined" && console.log)
  ? (...args) => console.log(...args)
  : (...args) => print(...args);

class FakeEvent {
  constructor(type) {
    this.type = type;
    this.defaultPrevented = false;
    this.target = null;
  }
  preventDefault() {
    this.defaultPrevented = true;
  }
}

class FakeTextNode {
  constructor(text) {
    this.nodeType = 3;
    this.textContent = String(text);
    this.parentNode = null;
  }
}

class FakeElement {
  constructor(tagName, ownerDoc) {
    this.nodeType = 1;
    this.tagName = String(tagName).toUpperCase();
    this.ownerDocument = ownerDoc;
    this.className = "";
    this._id = "";
    this._text = "";
    this.type = "";
    this.placeholder = "";
    this.value = "";
    this.title = "";
    this.rows = 0;
    this.disabled = false;
    this.hidden = false;
    this.selected = false;
    this.style = {};
    this.attrs = Object.create(null);
    this.listeners = Object.create(null);
    this.children = [];
    this.parentNode = null;
  }
  get id() {
    return this._id;
  }
  set id(v) {
    this._id = String(v || "");
  }
  get textContent() {
    if (this.children.length === 0) return this._text;
    return this._text + this.children.map((c) => c.textContent || "").join("");
  }
  set textContent(v) {
    this.children = [];
    this._text = v == null ? "" : String(v);
  }
  setAttribute(k, v) {
    const sk = String(k);
    const sv = String(v);
    this.attrs[sk] = sv;
    if (sk === "id") this._id = sv;
  }
  getAttribute(k) {
    return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null;
  }
  removeAttribute(k) {
    delete this.attrs[k];
  }
  addEventListener(ev, fn) {
    if (!this.listeners[ev]) this.listeners[ev] = [];
    this.listeners[ev].push(fn);
  }
  dispatchEvent(ev) {
    ev.target = ev.target || this;
    const list = this.listeners[ev.type] || [];
    const results = [];
    for (const fn of list) {
      results.push(fn.call(this, ev));
    }
    return results;
  }
  click() {
    return this.dispatchEvent(new FakeEvent("click"));
  }
  focus() {}
  select() {}
  appendChild(child) {
    if (child == null) return child;
    if (child.parentNode && child.parentNode !== this) {
      const idx = child.parentNode.children.indexOf(child);
      if (idx >= 0) child.parentNode.children.splice(idx, 1);
    }
    child.parentNode = this;
    this.children.push(child);
    return child;
  }
  replaceChildren(...nodes) {
    for (const old of this.children) old.parentNode = null;
    this.children = [];
    this._text = "";
    for (const n of nodes) {
      if (n == null) continue;
      if (typeof n === "string") {
        this.appendChild(new FakeTextNode(n));
      } else {
        this.appendChild(n);
      }
    }
  }
  remove() {
    if (!this.parentNode) return;
    const idx = this.parentNode.children.indexOf(this);
    if (idx >= 0) this.parentNode.children.splice(idx, 1);
    this.parentNode = null;
  }
  findAll(predicate, out = []) {
    if (predicate(this)) out.push(this);
    for (const c of this.children) {
      if (c && c.nodeType === 1) c.findAll(predicate, out);
    }
    return out;
  }
}

class FakeDocument {
  constructor() {
    this.readyState = "complete";
    this.listeners = Object.create(null);
    this.root = new FakeElement("html", this);
    this.head = new FakeElement("head", this);
    this.body = new FakeElement("body", this);
    this.root.appendChild(this.head);
    this.root.appendChild(this.body);

    const meta = new FakeElement("meta", this);
    meta.setAttribute("name", "cuecraft-token");
    meta.content = "test-csrf-token-123";
    this.head.appendChild(meta);

    const ids = [
      "profile-tabs",
      "summary-strip",
      "cooldown-banner",
      "status-filters",
      "search-form",
      "search-input",
      "queue-list",
      "detail-pane",
      "detail-container",
      "btn-open-import",
      "btn-close-import",
      "btn-cancel-import",
      "btn-submit-import",
      "import-modal",
      "import-form",
      "import-profile",
      "import-title",
      "import-url",
      "import-author",
      "import-image-texts",
      "import-body",
      "lightbox-modal",
      "lightbox-img",
      "btn-close-lightbox",
      "toast-stack",
    ];
    for (const id of ids) {
      const el = new FakeElement("div", this);
      el.id = id;
      this.body.appendChild(el);
    }
  }
  createElement(tag) {
    return new FakeElement(tag, this);
  }
  createTextNode(text) {
    return new FakeTextNode(text);
  }
  getElementById(id) {
    const found = this.root.findAll((n) => n.id === id);
    return found.length > 0 ? found[0] : null;
  }
  querySelector(sel) {
    if (sel === 'meta[name="cuecraft-token"]') {
      const metas = this.head.findAll(
        (n) => n.tagName === "META" && n.getAttribute("name") === "cuecraft-token"
      );
      return metas[0] || null;
    }
    return null;
  }
  addEventListener(ev, fn) {
    if (!this.listeners[ev]) this.listeners[ev] = [];
    this.listeners[ev].push(fn);
  }
  execCommand() {
    return true;
  }
}

const doc = new FakeDocument();
globalThis.window = globalThis;
globalThis.document = doc;
globalThis.Event = FakeEvent;
globalThis.setTimeout = () => 0;
globalThis.open = () => null;
Object.defineProperty(globalThis, "navigator", {
  value: { clipboard: { writeText: async () => {} } },
  configurable: true,
});
if (!globalThis.crypto) {
  let seq = 1;
  globalThis.crypto = {
    randomUUID: () => "uuid-mock-" + (seq++),
  };
}

const assistNoteId = "6900000000000000000000a1";
const observeNoteId = "6900000000000000000000b2";

const deferredAssistCueCalls = [];
const observedPosts = [];
let nextObserveShould409 = false;
let cueFetchLog = [];
let queueFetchLog = [];

function jsonResp(status, obj) {
  return {
    ok: status >= 200 && status < 300,
    status: status,
    json: async () => obj,
  };
}

globalThis.fetch = function (path, opts) {
  const payload = JSON.parse((opts && opts.body) || "{}");
  if (path === "/api/meta") {
    return Promise.resolve(
      jsonResp(200, {
        profiles: [
          {
            slug: "bailing-ai",
            name: "白领AI",
            mode: "assist",
            platform: "xiaohongshu",
            account_label: "main",
            skip_reasons: ["机构软广"],
            keywords: [],
            has_applied_skill: true,
          },
          {
            slug: "kaobian",
            name: "考编答疑",
            mode: "observe",
            platform: "xiaohongshu",
            account_label: "main",
            skip_reasons: ["机构软广"],
            keywords: [],
            has_applied_skill: false,
          },
        ],
        summary: { cues: 2, pending: 2, replies: 0, skips: 0, skills: 1 },
        active_cooldown: null,
      })
    );
  }

  if (path === "/api/queue") {
    queueFetchLog.push(payload.profile_key);
    if (payload.profile_key === "bailing-ai") {
      return Promise.resolve(
        jsonResp(200, {
          profile_key: "bailing-ai",
          status: "new",
          counts: { new: 1, all: 1 },
          items: [
            {
              profile_key: "bailing-ai",
              platform: "xiaohongshu",
              note_id: assistNoteId,
              status: "new",
              note_type: "image",
              title: "阶段2待起草求助帖",
              body: "想学工作流自动化",
              url: "https://www.xiaohongshu.com/explore/" + assistNoteId,
            },
          ],
        })
      );
    }
    return Promise.resolve(
      jsonResp(200, {
        profile_key: "kaobian",
        status: "new",
        counts: { new: 1, all: 1 },
        items: [
          {
            profile_key: "kaobian",
            platform: "xiaohongshu",
            note_id: observeNoteId,
            status: "new",
            note_type: "image",
            title: "阶段1纯旁观考编帖",
            body: "申论小题怎么提速",
            url: "https://www.xiaohongshu.com/explore/" + observeNoteId,
          },
        ],
      })
    );
  }

  if (path === "/api/cue") {
    cueFetchLog.push(payload.profile_key + ":" + payload.note_id);
    if (payload.profile_key === "bailing-ai") {
      return new Promise((resolve) => {
        deferredAssistCueCalls.push(() =>
          resolve(
            jsonResp(200, {
              profile_key: "bailing-ai",
              mode: "assist",
              has_applied_skill: true,
              cue: {
                profile_key: "bailing-ai",
                platform: "xiaohongshu",
                note_id: assistNoteId,
                status: "drafted",
                title: "阶段2待起草求助帖",
                body: "想学工作流自动化",
                url: "https://www.xiaohongshu.com/explore/" + assistNoteId,
                tags: [],
              },
              images: [],
              comments: [],
              observations: [],
              deliveries: [],
              draft: {
                draft_id: 901,
                skill_version_id: 3,
                model: "stage2-model",
                draft_text: "SECRET_ASSIST_DRAFT_MUST_NEVER_APPEAR_IN_OBSERVE",
              },
            })
          )
        );
      });
    }
    return Promise.resolve(
      jsonResp(200, {
        profile_key: "kaobian",
        mode: "observe",
        has_applied_skill: false,
        cue: {
          profile_key: "kaobian",
          platform: "xiaohongshu",
          note_id: observeNoteId,
          status: "new",
          title: "阶段1纯旁观考编帖",
          body: "申论小题怎么提速",
          url: "https://www.xiaohongshu.com/explore/" + observeNoteId,
          tags: [],
        },
        images: [],
        comments: [],
        observations: [],
        deliveries: [],
        draft: null,
      })
    );
  }

  if (path === "/api/observe") {
    observedPosts.push(payload);
    if (nextObserveShould409) {
      nextObserveShould409 = false;
      return Promise.resolve(
        jsonResp(409, { error: "该条目已有更新的观察记录，请刷新页面后重试" })
      );
    }
    return Promise.resolve(
      jsonResp(200, { obs_id: 501, delivery_id: 601, status: "handed_off" })
    );
  }

  throw new Error("Unexpected fetch path: " + path);
};

async function flushMicrotasks(rounds = 12) {
  for (let i = 0; i < rounds; i += 1) {
    await Promise.resolve();
  }
}
"""

    driver_js = r"""
(async () => {
  await flushMicrotasks(20);

  // 1. 此时 bootstrap 已发出 bailing-ai (assist) 的 /api/cue 请求，挂在 deferredAssistCueCalls[0]
  if (deferredAssistCueCalls.length !== 1) {
    throw new Error(
      "Expected 1 in-flight assist /api/cue request, got " + deferredAssistCueCalls.length
    );
  }

  // 2. 用户切换到阶段 1 分组 kaobian (observe)
  const tabsWrap = doc.getElementById("profile-tabs");
  const kaobianTab = tabsWrap.children.find((btn) => btn.textContent.includes("kaobian"));
  if (!kaobianTab) {
    throw new Error("Could not find kaobian profile tab");
  }
  kaobianTab.click();
  await flushMicrotasks(25);

  // 3. observe 详情响应已先返回并渲染；现在让迟到的旧 assist 响应（含 draft_id=901）晚一步返回！
  deferredAssistCueCalls[0]();
  await flushMicrotasks(25);

  const detailContainer = doc.getElementById("detail-container");
  const draftBoxes = detailContainer.findAll((n) =>
    String(n.className || "").includes("draft-box")
  );
  const assistCards = detailContainer.findAll((n) =>
    String(n.className || "").includes("assist-card")
  );
  const fullDetailText = detailContainer.textContent;

  if (draftBoxes.length !== 0 || assistCards.length !== 0) {
    throw new Error("Stage 2 draft-box leaked into Stage 1 observe view!");
  }
  if (fullDetailText.includes("SECRET_ASSIST_DRAFT_MUST_NEVER_APPEAR_IN_OBSERVE")) {
    throw new Error("Stage 2 draft text leaked into Stage 1 DOM!");
  }
  if (!fullDetailText.includes("阶段1纯旁观考编帖")) {
    throw new Error("Expected observe cue title to remain rendered, got: " + fullDetailText);
  }

  // 4. 先测试 409 Conflict 自动刷新队列与详情
  const replyInput = doc.getElementById("human-reply-input");
  replyInput.value = "先圈高频动宾短语再按主体归并";
  replyInput.dispatchEvent(new FakeEvent("input"));

  const buttons = detailContainer.findAll((n) => n.tagName === "BUTTON");
  const submitBtn = buttons.find((b) => b.textContent.includes("先记录再复制回复"));
  if (!submitBtn) {
    throw new Error("Could not find observe reply submit button");
  }

  const queueCallsBefore409 = queueFetchLog.length;
  const cueCallsBefore409 = cueFetchLog.length;
  nextObserveShould409 = true;
  await Promise.all(submitBtn.click());
  await flushMicrotasks(30);

  const toastText = doc.getElementById("toast-stack").textContent;
  if (!toastText.includes("409") || !toastText.includes("自动刷新")) {
    throw new Error("Expected 409 conflict toast, got: " + toastText);
  }
  if (queueFetchLog.length <= queueCallsBefore409 || cueFetchLog.length <= cueCallsBefore409) {
    throw new Error("Expected 409 conflict handler to auto-refresh queue and cue detail");
  }

  // 5. 刷新后在当前 observe 页面正常提交，断言提交上下文绝不串到 bailing-ai，也绝不带 draft_id
  const replyInputAfter = doc.getElementById("human-reply-input");
  replyInputAfter.value = "刷新后纯人工回复正文";
  replyInputAfter.dispatchEvent(new FakeEvent("input"));
  const submitBtnAfter = detailContainer
    .findAll((n) => n.tagName === "BUTTON")
    .find((b) => b.textContent.includes("先记录再复制回复"));

  observedPosts.length = 0;
  await Promise.all(submitBtnAfter.click());
  await flushMicrotasks(30);

  if (observedPosts.length !== 1) {
    throw new Error("Expected 1 /api/observe submission, got " + observedPosts.length);
  }
  const sent = observedPosts[0];
  if (sent.profile_key !== "kaobian" || sent.note_id !== observeNoteId) {
    throw new Error("Cross-profile submission mismatch: " + JSON.stringify(sent));
  }
  if ("draft_id" in sent || "draft_visible" in sent) {
    throw new Error("Observe submission leaked draft fields: " + JSON.stringify(sent));
  }

  // 6. 旧 DOM 按钮闭包防串组：拿着旧分组按钮引用在切换分组后点击，必须被 boundProfileSlug 拦截
  const staleBtn = submitBtnAfter;
  const bailingTab = doc
    .getElementById("profile-tabs")
    .children.find((btn) => btn.textContent.includes("bailing-ai"));
  bailingTab.click();
  await flushMicrotasks(10);

  observedPosts.length = 0;
  await Promise.all(staleBtn.click());
  await flushMicrotasks(10);
  if (observedPosts.length !== 0) {
    throw new Error("Stale observe button must not submit after profile switch!");
  }

  emit("PASS_RACE_ISOLATION:" + JSON.stringify({ sentProfile: sent.profile_key }));
})().catch((err) => {
  emit("FAIL_RACE_ISOLATION:" + (err && err.stack ? err.stack : String(err)));
  if (typeof process !== "undefined" && process.exit) {
    process.exit(1);
  }
  throw err;
});
"""

    script_file = tmp_path / "verify_app_race.js"
    script_file.write_text(
        harness_js + "\n" + app_js_source + "\n" + driver_js,
        encoding="utf-8",
    )

    proc = subprocess.run(
        [js_bin, str(script_file)],
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    assert proc.returncode == 0, f"{runtime_kind} 执行 app.js 失败:\n{combined}"
    assert "PASS_RACE_ISOLATION:" in combined, f"未收到断言通过标记:\n{combined}"
    assert "FAIL_RACE_ISOLATION:" not in combined
