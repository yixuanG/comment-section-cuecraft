"""小红书纯函数解析与只读 CDP 采集源离线单元测试（使用假 Page 与本地 JSON 夹具，零网络请求）。"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from comment_section_cuecraft import browser as browser_mod
from comment_section_cuecraft.config import Browser as BrowserCfg
from comment_section_cuecraft.config import Config
from comment_section_cuecraft.errors import (
    CollectError,
    FilterNotApplied,
    ItemUnavailable,
    LockBusy,
    LoginRequired,
    RiskControl,
)
from comment_section_cuecraft.models import CueRef, KeywordProfile
from comment_section_cuecraft.runner import exclusive_lock
from comment_section_cuecraft.sources import xiaohongshu as xhs_mod
from comment_section_cuecraft.sources import xiaohongshu_parse as xp
from comment_section_cuecraft.sources.xiaohongshu import (
    _PROMPT_TEXT,
    PageText,
    XiaohongshuSource,
    check_api,
    login_xiaohongshu,
)
from comment_section_cuecraft.throttle import Throttle

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "xiaohongshu"
IMAGE_ENTRY = json.loads((FIXTURES / "note_image_help.json").read_text(encoding="utf-8"))
VIDEO_ENTRY = json.loads((FIXTURES / "note_video_help.json").read_text(encoding="utf-8"))
SEARCH_MIXED = json.loads((FIXTURES / "search_mixed.json").read_text(encoding="utf-8"))

IMG_ID = IMAGE_ENTRY["note"]["noteId"]
VID_ID = VIDEO_ENTRY["note"]["noteId"]


# ---------- 1. 纯函数解析测试 ----------


def test_normalize_image_and_video_cues_with_comments_and_images() -> None:
    cue_img = xp.normalize_cue(IMAGE_ENTRY["note"], fetched_at=1796560000)
    assert cue_img.platform == "xiaohongshu"
    assert cue_img.note_id == IMG_ID
    assert cue_img.note_type == "image"
    assert cue_img.url == f"https://www.xiaohongshu.com/explore/{IMG_ID}"
    assert "xsec_token" not in cue_img.url
    assert cue_img.origin == "www.xiaohongshu.com"
    assert cue_img.title == "求助！！"
    assert "这两个课程上课模式" in cue_img.body
    assert cue_img.published_at == 1796550000
    assert (cue_img.likes, cue_img.collects, cue_img.comments_count, cue_img.shares) == (1, 0, 3, 0)
    assert cue_img.tags == ["新加坡留学", "择校求助"]
    assert cue_img.author_name == "示例求助同学"

    # 图片提取：自动升 https，稳定去查询串 image_key
    imgs = xp.extract_images(IMAGE_ENTRY["note"])
    assert len(imgs) == 2
    assert imgs[0].idx == 0
    assert imgs[0].url == "https://sns-webpic-qc.xhscdn.com/example/cover_0.webp"
    assert imgs[0].image_key == "example/cover_0.webp"
    assert imgs[1].idx == 1
    assert imgs[1].url == "https://sns-webpic-qc.xhscdn.com/example/slide_1.webp"

    # 一级 + 二级评论提取：parent_id 与 rank
    comments = xp.normalize_comments(IMG_ID, IMAGE_ENTRY["comments"]["list"], fetched_at=1796560000)
    assert len(comments) == 2
    assert comments[0].comment_id == "69100000000000000c000001"
    assert comments[0].parent_id == ""
    assert comments[0].rank == 0
    assert comments[0].published_at == 1796553600
    assert comments[1].comment_id == "69100000000000000c000002"
    assert comments[1].parent_id == "69100000000000000c000001"
    assert comments[1].rank == 1
    assert "dms 会不会很难申本科" in comments[1].text

    # 视频笔记同样正常解析，标题为空时回退到 desc 首行前 80 字
    video_no_title = {**VIDEO_ENTRY["note"], "title": "   "}
    cue_vid = xp.normalize_cue(video_no_title, origin="https://www.rednote.com")
    assert cue_vid.note_type == "video"
    assert cue_vid.origin == "www.rednote.com"
    assert cue_vid.title.startswith("上班太累了，行测刷题速度提不上去")
    assert len(xp.extract_images(VIDEO_ENTRY["note"])) == 1


def test_extract_images_priority_and_deduplication() -> None:
    note = {
        "image_list": [
            {
                "info_list": [
                    {"image_scene": "WB_PRV", "url": "http://img.xhscdn.com/a/p1.webp?sign=1"},
                    {"image_scene": "WB_DFT", "url": "http://img.xhscdn.com/a/d1.webp?sign=2"},
                ],
                "url_pre": "http://img.xhscdn.com/a/pre1.webp",
            },
            {
                # 与上一张同 image_key（不同 CDN 子域与不同查询串），应自动去重
                "url_default": "https://sns-webpic-hw.xhscdn.com/a/d1.webp?sign=999",
            },
            {
                "infoList": [
                    {"imageScene": "WB_PRV", "url": "http://img.xhscdn.com/b/p2.webp?t=1"},
                ],
            },
            {
                "url_pre": "http://img.xhscdn.com/c/pre3.webp?x=1",
            },
            {
                "url": "http://img.xhscdn.com/d/raw4.webp",
            },
        ]
    }
    got = xp.extract_images(note)
    assert [(i.idx, i.url, i.image_key) for i in got] == [
        (0, "https://img.xhscdn.com/a/d1.webp?sign=2", "a/d1.webp"),
        (1, "https://img.xhscdn.com/b/p2.webp?t=1", "b/p2.webp"),
        (2, "https://img.xhscdn.com/c/pre3.webp?x=1", "c/pre3.webp"),
        (3, "https://img.xhscdn.com/d/raw4.webp", "d/raw4.webp"),
    ]


def test_note_id_token_and_count_helpers() -> None:
    uid = "5f1000000000000000000001"
    assert xp.note_id_from(IMG_ID) == IMG_ID
    assert xp.note_id_from(f"/explore/{IMG_ID}") == IMG_ID
    assert xp.note_id_from(f"/discovery/item/{VID_ID}?xsec_token=TK1") == VID_ID
    assert xp.note_id_from(f"https://xiaohongshu.com/explore/{IMG_ID}") == IMG_ID
    assert xp.note_id_from(f"https://www.xiaohongshu.com/explore/{IMG_ID}?xsec_token=TK1") == IMG_ID
    assert xp.note_id_from(f"https://rednote.com/discovery/item/{VID_ID}") == VID_ID
    assert xp.note_id_from(f"https://www.rednote.com/discovery/item/{VID_ID}") == VID_ID
    assert xp.note_id_from(f"https://www.xiaohongshu.com/user/profile/{uid}/{IMG_ID}") == IMG_ID
    assert xp.note_id_from(f"https://www.xiaohongshu.com/user/profile/{uid}") is None
    assert xp.note_id_from("https://xhslink.com/a/short") is None

    # 任意无关域名或伪造后缀域名一律返回 None
    for non_xhs in (
        f"https://example.com/explore/{IMG_ID}",
        f"https://evilxiaohongshu.com/explore/{IMG_ID}",
        f"https://xiaohongshu.com.evil.test/explore/{IMG_ID}",
        f"//example.com/explore/{IMG_ID}",
        f"example.com/explore/{IMG_ID}",
        f"ftp://www.xiaohongshu.com/explore/{IMG_ID}",
        f"分享链接 https://example.com/explore/{IMG_ID} 快看",
    ):
        assert xp.note_id_from(non_xhs) is None, f"无关链接必须拒绝：{non_xhs}"
    assert xp.token_from(f"https://example.com/explore/{IMG_ID}?xsec_token=FAKE") == ("", "")

    assert (
        xp.note_id_from(f"78 小红书分享文案 https://www.xiaohongshu.com/explore/{IMG_ID}，快来看")
        == IMG_ID
    )
    assert xp.token_from(
        f"https://www.xiaohongshu.com/explore/{IMG_ID}?xsec_token=TK_A&xsec_source=pc_search"
    ) == ("TK_A", "pc_search")
    assert xp.parse_count("1.2万") == 12000
    assert xp.parse_count("10万+") == 100000
    assert xp.parse_count("2,607") == 2607
    assert xp.parse_count("赞") is None


def test_normalize_cue_recursively_strips_all_xsec_credentials() -> None:
    dirty_note = {
        **copy.deepcopy(IMAGE_ENTRY["note"]),
        "xsecToken": "TOP_SECRET_TOK_1",
        "xsec_token": "TOP_SECRET_TOK_2",
        "xsecSource": "pc_search",
        "xsec_source": "pc_feed",
        "_xsec_debug": "INTERNAL_XSEC",
        "shareUrl": f"https://www.xiaohongshu.com/explore/{IMG_ID}?xsec_token=URL_TOK&xsec_source=pc&foo=1",
        "nested": {
            "xsecToken": "NESTED_TOK",
            "items": [
                {"id": "1", "xsec_token": "LIST_TOK", "xsec_source": "LIST_SRC", "keep": "ok"},
                {"_xsec_meta": "DROP_ME", "keep2": 42},
            ],
        },
    }
    cue = xp.normalize_cue(dirty_note, fetched_at=1796560000)
    serialized = json.dumps(cue.raw, ensure_ascii=False)
    for forbidden in (
        "AB_TOKEN_IMAGE_1",
        "TOP_SECRET_TOK_1",
        "TOP_SECRET_TOK_2",
        "INTERNAL_XSEC",
        "URL_TOK",
        "NESTED_TOK",
        "LIST_TOK",
        "LIST_SRC",
        "DROP_ME",
        "xsecToken",
        "xsec_token",
        "xsecSource",
        "xsec_source",
        "_xsec_",
    ):
        assert forbidden not in serialized
    assert cue.raw["nested"]["items"][0]["keep"] == "ok"
    assert cue.raw["nested"]["items"][1]["keep2"] == 42
    assert "foo=1" in cue.raw["shareUrl"]
    # 原输入字典未被就地破坏（不影响调用方后续提取 NoteAccess）
    assert dirty_note["xsecToken"] == "TOP_SECRET_TOK_1"


def test_card_refs_filters_non_notes_and_backfills_missing_token() -> None:
    items = SEARCH_MIXED["data"]["items"]
    all_refs = xp.card_refs(items, note_type="all")
    assert [(r.note_id, r.card_type) for r in all_refs] == [
        (IMG_ID, "image"),
        (VID_ID, "video"),
    ]
    assert [r.note_id for r in xp.card_refs(items, note_type="image")] == [IMG_ID]
    assert [r.note_id for r in xp.card_refs(items, note_type="video")] == [VID_ID]

    # 去重保序 + 后出现的 xsec_token 补齐前一条缺失 token
    a, b = "a" * 24, "b" * 24
    dup_cards = [
        {"id": a, "noteCard": {"type": "normal"}},
        {"id": b, "xsecToken": "TB", "noteCard": {"type": "video"}},
        {"id": a, "model_type": "note", "xsec_token": "TA", "note_card": {"type": "normal"}},
    ]
    deduped = xp.card_refs(dup_cards, note_type="all")
    assert [(r.note_id, r.xsec_token, r.card_type) for r in deduped] == [
        (a, "TA", "image"),
        (b, "TB", "video"),
    ]


def test_verify_search_post_data_both_payload_formats_and_rejections() -> None:
    p_default = KeywordProfile(
        name="默认组",
        slug="default-prof",
        sort_by="comprehensive",
        note_type="all",
        publish_time="anytime",
    )
    p_strict = KeywordProfile(
        name="严格组",
        slug="strict-prof",
        sort_by="latest",
        note_type="image",
        publish_time="week",
    )

    ok, app = xp.verify_search_post_data('{"keyword":"考编"}', p_default)
    assert ok is True and app["sort_by"] == "comprehensive"
    assert (
        xp.verify_search_post_data('{"keyword":"考编"}', p_default, expected_keyword="  考编 ")
        == (True, app)
    )
    assert (
        xp.verify_search_post_data('{"keyword":"留学"}', p_default, expected_keyword="考编")
        == (False, {})
    )
    assert (
        xp.verify_search_post_data('{"sort":"general"}', p_default, expected_keyword="考编")
        == (False, {})
    )

    # 2026 filters 数组格式（即使同时残留旧版默认 sort="general", note_type=0 也以 filters 为准）
    modern_payload = json.dumps(
        {
            "keyword": "留学",
            "sort": "general",
            "note_type": 0,
            "filters": [
                {"type": "sort_type", "tags": ["time_descending"]},
                {"type": "filter_note_type", "tags": ["图文笔记"]},
                {"type": "filter_note_time", "tags": ["一周内"]},
            ],
        },
        ensure_ascii=False,
    )
    ok2, app2 = xp.verify_search_post_data(modern_payload, p_strict)
    assert ok2 is True
    assert app2 == {"sort_by": "latest", "note_type": "image", "publish_time": "week"}

    # 旧版平铺格式
    p_flat = KeywordProfile(
        name="平铺组",
        slug="flat-prof",
        sort_by="latest",
        note_type="video",
        publish_time="anytime",
    )
    ok3, app3 = xp.verify_search_post_data('{"sort":"time_descending","note_type":1}', p_flat)
    assert ok3 is True and app3["note_type"] == "video"

    # 缺少目标时间窗口 -> 必须返回 False
    missing_time = '{"sort":"time_descending","note_type":2}'
    assert xp.verify_search_post_data(missing_time, p_strict)[0] is False

    # 综合排序响应混入严格组 -> 必须返回 False
    assert xp.verify_search_post_data('{"sort":"general","note_type":0}', p_strict)[0] is False

    # 非法或空 JSON -> 一律 False
    assert xp.verify_search_post_data("", p_default) == (False, {})
    assert xp.verify_search_post_data("{bad-json", p_default) == (False, {})


# ---------- 2. 假 Page 与 XiaohongshuSource 采集/风控测试 ----------


def _api_resp(
    path: str,
    data: Any,
    *,
    status: int = 200,
    code: int = 0,
    post_data: str = "",
    pre_cutoff: bool = False,
    superseded: bool = False,
    verify: str = "",
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "url": f"https://edith.xiaohongshu.com/api/sns/web{path}",
        "method": "POST" if post_data else "GET",
        "post_data": post_data,
        "status": status,
        "json": {"code": code, "success": code == 0, "data": data} if data is not None else None,
    }
    if pre_cutoff:
        item["pre_cutoff"] = True
    if superseded:
        item["superseded"] = True
    if verify:
        item["verify"] = verify
    return item


class FakeXhsPage:
    """纯内存假浏览器标签页，模拟导航、DOM 状态、筛选点击、clear_responses 与滚动翻页。"""

    def __init__(self, *, origin: str = "https://www.xiaohongshu.com", guest: bool = False) -> None:
        self.origin = origin
        self.guest = guest
        self.sites: dict[str, dict[str, Any]] = {}
        self.opened: list[str] = []
        self.actions: list[str] = []
        self.scrolls: list[str] = []
        self.cleared: list[str] = []
        self.now: dict[str, Any] = {}
        self._queue: list[dict[str, Any]] = []

    def goto(self, url: str) -> str:
        self.opened.append(url)
        actual = url.replace("https://www.xiaohongshu.com", self.origin)
        self.now = {
            "url": actual,
            "state": {},
            "text": "",
            "user_text": [],
            "api": [],
            "on_filter": [],
            "on_scroll": [],
            "filter_open": "opened",
            "filter_click": "clicked",
            "moves": True,
        }
        for key, site in self.sites.items():
            if key in actual or key in url:
                self.now.update(copy.deepcopy(site))
        if actual.endswith("/explore") and not self.now["api"] and not self.now.get("bare"):
            uid = "u1" if not self.guest else ""
            self.now["api"] = [_api_resp("/v2/user/me", {"guest": self.guest, "user_id": uid})]
        self._queue = list(self.now["api"])
        return str(self.now["url"])

    def url(self) -> str:
        return str(self.now.get("url") or "")

    def text(self) -> str:
        return str(self.now.get("text") or "")

    def clear_responses(self, part: str = "") -> None:
        self.cleared.append(part)
        if not part:
            self._queue.clear()
        else:
            self._queue = [r for r in self._queue if part not in r["url"]]

    def eval_json(self, expression: str) -> Any:
        state = self.now.get("state") or {}
        if "noteDetailMap" in expression:
            return state.get("note")
        if "s.search" in expression:
            return state.get("search")
        if "userInfo" in expression:
            return None if self.now.get("bare") else {"guest": self.guest}
        if "no-filter" in expression:
            self.actions.append("open-filter")
            if self.now.get("jump_on_filter"):
                self.now["url"] = self.now["jump_on_filter"]
            return self.now.get("filter_open", "opened")
        if "no-panel" in expression:
            self.actions.append("click-filter")
            res = self.now.get("filter_click", "clicked")
            if res == "clicked" and self.now.get("on_filter"):
                batch = self.now["on_filter"].pop(0)
                self._queue.extend(batch if isinstance(batch, list) else [batch])
            return res
        if expression == _PROMPT_TEXT:
            return {"page": self.now.get("text", ""), "skip": self.now.get("user_text", [])}
        raise AssertionError(f"未预期的脚本调用：{expression}")

    def responses(self, part: str, settle: float = 0.5, wait: float = 0.0) -> list[dict[str, Any]]:
        if self.now.get("jump_on_wait"):
            self.now["url"] = self.now.pop("jump_on_wait")
        got = [r for r in self._queue if part in r["url"]]
        self._queue = [r for r in self._queue if all(r is not g for g in got)]
        return got

    def scroll(self, selector: str = "", pixels: int = 1600) -> bool:
        self.scrolls.append(selector)
        if self.now.get("jump_on_scroll"):
            self.now["url"] = self.now.pop("jump_on_scroll")
        if selector != ".comments-container" and self.now.get("on_scroll"):
            self._queue.extend(self.now["on_scroll"].pop(0))
        return bool(self.now.get("moves", True))

    def wait(self, seconds: float) -> None:
        self.actions.append(f"wait:{seconds}")


def _make_source(*, origin: str = "https://www.xiaohongshu.com", guest: bool = False):
    page = FakeXhsPage(origin=origin, guest=guest)
    src = XiaohongshuSource(page, Throttle(0, 0, sleep=lambda _: None))
    return src, page


def test_search_requires_login_with_cuecraft_hint() -> None:
    src, page = _make_source(guest=True)
    prof = KeywordProfile(name="考编", slug="kaobian")
    with pytest.raises(LoginRequired, match="cuecraft login xiaohongshu"):
        src.search(prof, "考编 求助", 5)
    assert page.opened == ["https://www.xiaohongshu.com/explore"]


def test_search_verifies_post_data_and_discards_pre_cutoff_and_superseded() -> None:
    src, page = _make_source()
    prof = KeywordProfile(
        name="留学",
        slug="liuxue-zexiao",
        sort_by="latest",
        note_type="all",
        publish_time="week",
    )
    old_id = "f" * 24
    mid_id = "e" * 24
    page2_id = "d" * 24

    valid_post = json.dumps(
        {
            "keyword": "新加坡 留学",
            "filters": [
                {"type": "sort_type", "tags": ["time_descending"]},
                {"type": "filter_note_time", "tags": ["一周内"]},
            ],
        },
        ensure_ascii=False,
    )

    page.sites["/search_result"] = {
        # 首屏综合结果：必须在 clear_responses 时被丢弃
        "api": [
            _api_resp(
                "/v1/search/notes",
                {"items": [{"id": old_id, "model_type": "note", "note_card": {"type": "normal"}}]},
                post_data='{"sort":"general","note_type":0}',
            )
        ],
        "on_filter": [
            # 第一次点击「最新」产生的中间请求（superseded 且缺一周内）+ 迟到的 pre_cutoff 旧请求
            [
                _api_resp(
                    "/v1/search/notes",
                    {
                        "items": [
                            {"id": old_id, "model_type": "note", "note_card": {"type": "normal"}}
                        ]
                    },
                    post_data='{"sort":"general"}',
                    pre_cutoff=True,
                ),
                _api_resp(
                    "/v1/search/notes",
                    {
                        "items": [
                            {"id": mid_id, "model_type": "note", "note_card": {"type": "normal"}}
                        ]
                    },
                    post_data='{"sort":"time_descending"}',
                    superseded=True,
                ),
            ],
            # 第二次点击「一周内」后的有效核验响应
            [
                _api_resp(
                    "/v1/search/notes",
                    copy.deepcopy(SEARCH_MIXED["data"]),
                    post_data=valid_post,
                )
            ],
        ],
        "on_scroll": [
            [
                _api_resp(
                    "/v1/search/notes",
                    {
                        "has_more": False,
                        "items": [
                            {
                                "id": page2_id,
                                "model_type": "note",
                                "xsec_token": "TK_P2",
                                "note_card": {"type": "normal"},
                            }
                        ],
                    },
                    post_data=valid_post,
                )
            ]
        ],
    }

    batch = src.search(prof, "新加坡 留学", 3)
    assert "/search/notes" in page.cleared
    assert batch.filter_verified is True
    assert batch.exhausted is True
    assert [r.note_id for r in batch.refs] == [IMG_ID, VID_ID, page2_id]
    assert old_id not in {r.note_id for r in batch.refs}
    assert mid_id not in {r.note_id for r in batch.refs}


@pytest.mark.parametrize(
    "site_patch",
    [
        {"filter_open": "no-filter"},
        {"filter_click": "no-option"},
        {
            # 点击成功但平台只返回未带筛选参数的综合结果 -> 绝不静默混入，严格抛 FilterNotApplied
            "on_filter": [
                [],
                [
                    _api_resp(
                        "/v1/search/notes",
                        copy.deepcopy(SEARCH_MIXED["data"]),
                        post_data='{"sort":"general","note_type":0}',
                    )
                ],
            ]
        },
    ],
)
def test_search_strictly_raises_filter_not_applied_when_unverified(
    site_patch: dict[str, Any],
) -> None:
    src, page = _make_source()
    prof = KeywordProfile(
        name="考编",
        slug="kaobian",
        sort_by="latest",
        note_type="all",
        publish_time="week",
    )
    page.sites["/search_result"] = site_patch
    with pytest.raises(FilterNotApplied):
        src.search(prof, "考编 求助", 5)


def test_risk_control_codes_captcha_and_pagetext_excludes_user_content() -> None:
    # 1. 接口状态码 461 / 业务码 300017 / verify 头 / -1 限流提示
    with pytest.raises(RiskControl):
        check_api([{"status": 461, "json": None}])
    with pytest.raises(RiskControl):
        check_api([{"status": 200, "json": {"code": 300017, "msg": "访问频繁"}}])
    with pytest.raises(RiskControl):
        check_api([{"status": 200, "json": {"code": 0, "data": {}}, "verify": "slider"}])
    with pytest.raises(RiskControl):
        check_api([{"status": 200, "json": {"code": -1, "msg": "搜索次数已达今日上限"}}])

    # 2. PageText 扣除用户笔记/评论正文里的「安全验证」「滑块」，不误报风控；平台外层出现时准确识别
    harmless = PageText(
        {
            "page": "帖子标题：前端滑块组件与安全验证实现\n热评：遇到访问频繁可以做节流",
            "skip": [
                "帖子标题：前端滑块组件与安全验证实现",
                "热评：遇到访问频繁可以做节流",
            ],
        }
    )
    assert harmless.first(xhs_mod.RISK_TEXT) is None

    blocked = PageText(
        {
            "page": "安全验证 请拖动滑块\n帖子：普通求助帖",
            "skip": ["帖子：普通求助帖"],
        }
    )
    assert blocked.first(xhs_mod.RISK_TEXT) == "安全验证"

    # 3. 搜索中途跳往验证码页 -> 抛 RiskControl（而非 FilterNotApplied）
    src, page = _make_source()
    prof = KeywordProfile(name="考编", slug="kaobian", sort_by="latest", publish_time="week")
    page.sites["/search_result"] = {
        "jump_on_wait": "https://www.xiaohongshu.com/website-login/captcha?redirectPath=x"
    }
    with pytest.raises(RiskControl):
        src.search(prof, "考编", 5)


def test_rednote_origin_fetch_both_image_and_video_and_visibility_check() -> None:
    src, page = _make_source(origin="https://www.rednote.com", guest=False)
    img_entry = copy.deepcopy(IMAGE_ENTRY)
    img_entry["comments"]["hasMore"] = True

    page.sites[f"/discovery/item/{IMG_ID}"] = {
        "state": {"note": img_entry},
        "on_scroll": [
            [
                _api_resp(
                    "/v2/comment/page",
                    {
                        "has_more": False,
                        "comments": [
                            {
                                "id": "c_extra_1",
                                "content": "DAC 偏会计财务，DIB 偏国际商务，追求好毕业选 DMS。",
                                "like_count": "6",
                                "create_time": 1796560000000,
                                "user_info": {"nickname": "学姐答疑"},
                            }
                        ],
                    },
                )
            ]
        ],
    }
    page.sites[f"/discovery/item/{VID_ID}"] = {"state": {"note": copy.deepcopy(VIDEO_ENTRY)}}

    # 图文详情页（rednote /discovery/item/ 路径 + 滚动补齐热评 + 独立 NoteAccess）
    f_img = src.fetch(
        CueRef(platform="xiaohongshu", note_id=IMG_ID, xsec_token="TK_I", xsec_source="pc_search"),
        comments_top_n=10,
    )
    assert page.opened[-1] == (
        f"https://www.rednote.com/discovery/item/{IMG_ID}?xsec_token=TK_I&xsec_source=pc_search"
    )
    assert f_img.cue.origin == "www.rednote.com"
    assert f_img.cue.note_type == "image"
    assert len(f_img.images) == 2
    assert len(f_img.comments) == 3
    assert f_img.access is not None and f_img.access.xsec_token == "TK_I"

    # 视频详情页同样放行
    f_vid = src.fetch(CueRef(platform="xiaohongshu", note_id=VID_ID, xsec_token="TK_V"))
    assert f_vid.cue.note_type == "video"

    # 只读评论可见性抽检：visible / not_found / note_gone / unknown
    page.sites[f"/discovery/item/{IMG_ID}"]["on_scroll"] = [
        [
            _api_resp(
                "/v2/comment/page",
                {
                    "has_more": False,
                    "comments": [
                        {
                            "id": "c_target_99",
                            "content": "DAC偏会计财务，DIB偏国际商务，追求好毕业选DMS。",
                            "like_count": "2",
                        }
                    ],
                },
            )
        ]
    ]
    res, cid, sim = src.check_comment_visibility(
        CueRef(platform="xiaohongshu", note_id=IMG_ID, xsec_token="TK_I"),
        "DAC 偏会计财务，DIB 偏国际商务，追求好毕业选 DMS。",
    )
    assert res == "visible" and cid == "c_target_99" and sim >= 0.95

    res_nf, cid_nf, _ = src.check_comment_visibility(
        CueRef(platform="xiaohongshu", note_id=VID_ID, xsec_token="TK_V"),
        "完全不存在的一段专业回复内容",
    )
    assert res_nf == "not_found" and cid_nf == ""

    gone_id = "9" * 24
    page.sites[f"/discovery/item/{gone_id}"] = {"text": "你访问的笔记不存在"}
    with pytest.raises(ItemUnavailable):
        src.fetch(CueRef(platform="xiaohongshu", note_id=gone_id, xsec_token="TK_G"))
    assert src.check_comment_visibility(
        CueRef(platform="xiaohongshu", note_id=gone_id, xsec_token="TK_G"),
        "任意评论",
    ) == ("note_gone", "", 0.0)

    broken_id = "8" * 24
    page.sites[f"/discovery/item/{broken_id}"] = {"text": "当前笔记暂时无法浏览"}
    with pytest.raises(CollectError):
        src.fetch(CueRef(platform="xiaohongshu", note_id=broken_id))
    assert src.check_comment_visibility(
        CueRef(platform="xiaohongshu", note_id=broken_id),
        "任意评论",
    ) == ("unknown", "", 0.0)


def test_login_xiaohongshu_uses_lock_and_closes_browser(tmp_path: Path, monkeypatch) -> None:
    cfg = Config(
        data_dir=tmp_path / "data",
        skills_dir=tmp_path / "skills",
        browser=BrowserCfg(headless=True),  # login 必须强制覆盖为有界面 headless=False
    )
    page = FakeXhsPage(guest=False)
    launched: dict[str, Any] = {"closed": 0}

    class _FakeOpened:
        def __init__(self, p: FakeXhsPage) -> None:
            self.page = p

        def close(self) -> None:
            launched["closed"] += 1

    def _fake_launch(binary: str, profile_dir: Path, headless: bool = False, **kw: Any):
        launched["headless"] = headless
        launched["profile_dir"] = profile_dir
        return _FakeOpened(page)

    monkeypatch.setattr(browser_mod, "find_browser", lambda path="": "/usr/bin/fake-chrome")
    monkeypatch.setattr(browser_mod, "launch", _fake_launch)

    ok = login_xiaohongshu(cfg, input_fn=lambda: "", log=lambda _: None)
    assert ok is True
    assert launched["headless"] is False
    assert launched["closed"] == 1

    # 互斥锁被占用时必须抛出 LockBusy
    with exclusive_lock(cfg.browser_lock_path("xiaohongshu")):
        with pytest.raises(LockBusy):
            login_xiaohongshu(cfg, input_fn=lambda: "", log=lambda _: None)


def test_pre_clear_risk_not_dropped_and_keyword_mismatch_rejected() -> None:
    prof = KeywordProfile(
        name="考编",
        slug="kaobian",
        sort_by="latest",
        note_type="all",
        publish_time="week",
    )

    # 1. 首屏 /search/notes 在 clear_responses 前已命中 461 风控 -> 绝不静默清空，必抛 RiskControl
    src_risk, page_risk = _make_source()
    page_risk.sites["/search_result"] = {
        "api": [_api_resp("/v1/search/notes", None, status=461)],
    }
    with pytest.raises(RiskControl):
        src_risk.search(prof, "考编 求助", 5)
    assert page_risk.cleared == []  # clear_responses 前即拦截

    # 1b. 若风控响应恰好在 responses() 之后、clear_responses() 排空瞬间到达，也绝不丢失
    src_race, page_race = _make_source()
    page_race.sites["/search_result"] = {"api": []}
    orig_clear = page_race.clear_responses

    def _clear_with_late_risk(part: str = "") -> list[dict[str, Any]]:
        orig_clear(part)
        return [_api_resp("/v1/search/notes", None, status=461)]

    page_race.clear_responses = _clear_with_late_risk  # type: ignore[method-assign]
    with pytest.raises(RiskControl):
        src_race.search(prof, "考编 求助", 5)

    # 2. 首屏筛选响应的 keyword 与当前搜索词不一致 -> 抛 FilterNotApplied
    src_kw1, page_kw1 = _make_source()
    wrong_kw_post = json.dumps(
        {
            "keyword": "别的旧搜索词",
            "filters": [
                {"type": "sort_type", "tags": ["time_descending"]},
                {"type": "filter_note_time", "tags": ["一周内"]},
            ],
        },
        ensure_ascii=False,
    )
    page_kw1.sites["/search_result"] = {
        "on_filter": [
            [],
            [
                _api_resp(
                    "/v1/search/notes",
                    copy.deepcopy(SEARCH_MIXED["data"]),
                    post_data=wrong_kw_post,
                )
            ],
        ],
    }
    with pytest.raises(FilterNotApplied):
        src_kw1.search(prof, "考编 求助", 5)

    # 3. 首次筛选通过，但滚动翻页 (_scroll_search) 的 keyword 漂移不匹配 -> 抛 FilterNotApplied
    src_kw2, page_kw2 = _make_source()
    good_kw_post = json.dumps(
        {
            "keyword": "考编 求助",
            "filters": [
                {"type": "sort_type", "tags": ["time_descending"]},
                {"type": "filter_note_time", "tags": ["一周内"]},
            ],
        },
        ensure_ascii=False,
    )
    page_kw2.sites["/search_result"] = {
        "on_filter": [
            [],
            [
                _api_resp(
                    "/v1/search/notes",
                    {
                        "has_more": True,
                        "items": [
                            {
                                "id": IMG_ID,
                                "model_type": "note",
                                "note_card": {"type": "normal"},
                            }
                        ],
                    },
                    post_data=good_kw_post,
                )
            ],
        ],
        "on_scroll": [
            [
                _api_resp(
                    "/v1/search/notes",
                    {"has_more": False, "items": []},
                    post_data=wrong_kw_post,
                )
            ]
        ],
    }
    with pytest.raises(FilterNotApplied, match="翻页"):
        src_kw2.search(prof, "考编 求助", 5)


def test_visibility_check_expected_comment_id_priority_and_incomplete_truncation_unknown() -> None:
    src, page = _make_source()

    # 1. expected_comment_id 精确命中优先：即使 App 发送前大幅改写文字也能返回 ("visible", cid, 1.0)
    entry_with_id = copy.deepcopy(IMAGE_ENTRY)
    entry_with_id["comments"]["hasMore"] = False
    page.sites[f"/explore/{IMG_ID}"] = {"state": {"note": entry_with_id}}

    res_id, got_cid, sim_id = src.check_comment_visibility(
        CueRef(platform="xiaohongshu", note_id=IMG_ID, xsec_token="TK1"),
        "完全改写后的另一段定稿文字",
        expected_comment_id="69100000000000000c000002",
    )
    assert (res_id, got_cid, sim_id) == ("visible", "69100000000000000c000002", 1.0)

    # 2. 评论列表未查全（hasMore=True 且被 max_comments=2 截断，或滚动未收到 has_more=False）：
    #    未命中时必须返回 "unknown"，绝不能误报为 "not_found"！
    truncated_entry = copy.deepcopy(IMAGE_ENTRY)
    truncated_entry["comments"]["hasMore"] = True
    page.sites[f"/explore/{IMG_ID}"] = {
        "state": {"note": truncated_entry},
        "on_scroll": [],  # 滚动无后续响应，未收到 has_more=False
    }

    res_trunc_limit, cid_tl, _ = src.check_comment_visibility(
        CueRef(platform="xiaohongshu", note_id=IMG_ID, xsec_token="TK1"),
        "排在第100楼尚未加载出来的专业回复",
        max_comments=2,
    )
    assert res_trunc_limit == "unknown" and cid_tl == ""

    res_trunc_idle, cid_ti, _ = src.check_comment_visibility(
        CueRef(platform="xiaohongshu", note_id=IMG_ID, xsec_token="TK1"),
        "排在第100楼尚未加载出来的专业回复",
        max_comments=50,
    )
    assert res_trunc_idle == "unknown" and cid_ti == ""

    # 3. 平台明确返回 has_more=False 且未超出 max_comments 查全后，未命中才返回 "not_found"
    page.sites[f"/explore/{IMG_ID}"] = {
        "state": {"note": truncated_entry},
        "on_scroll": [
            [_api_resp("/v2/comment/page", {"has_more": False, "comments": []})],
        ],
    }
    res_complete_nf, cid_nf, _ = src.check_comment_visibility(
        CueRef(platform="xiaohongshu", note_id=IMG_ID, xsec_token="TK1"),
        "查全全部评论后依然不存在的回复",
        max_comments=50,
    )
    assert res_complete_nf == "not_found" and cid_nf == ""

    # 4. 缺少任何 has_more/hasMore 分页完结信号时，未命中必须返回 "unknown"
    no_signal_entry = copy.deepcopy(IMAGE_ENTRY)
    no_signal_entry["comments"].pop("hasMore", None)
    no_signal_entry["comments"].pop("has_more", None)
    page.sites[f"/explore/{IMG_ID}"] = {"state": {"note": no_signal_entry}}
    res_no_sig, cid_ns, _ = src.check_comment_visibility(
        CueRef(platform="xiaohongshu", note_id=IMG_ID, xsec_token="TK1"),
        "没有分页完结信号时未找到的评论",
        max_comments=50,
    )
    assert res_no_sig == "unknown" and cid_ns == ""

    # 5. 指定 expected_comment_id 但该 ID 不在列表中时，即使存在同文其他评论也不得误判 visible
    same_text_entry = copy.deepcopy(IMAGE_ENTRY)
    same_text_entry["comments"]["hasMore"] = False
    page.sites[f"/explore/{IMG_ID}"] = {"state": {"note": same_text_entry}}
    res_wrong_id, cid_wid, _ = src.check_comment_visibility(
        CueRef(platform="xiaohongshu", note_id=IMG_ID, xsec_token="TK1"),
        "最简单就是dms",
        expected_comment_id="69100000000000000c999999",
    )
    assert res_wrong_id == "not_found" and cid_wid == ""

    # 6. 任意 xsec* 字段与百分号编码的 URL 查询键均被递归剥离
    dirty = copy.deepcopy(IMAGE_ENTRY["note"])
    dirty["xsecExtra"] = "SECRET_XSEC_EXTRA"
    dirty["nested"] = {
        "xsec_custom_sig": "SECRET_SIG",
        "url": "https://a.test/x?xsec_foo=BAR&ok=1",
        "encoded_url": "https://a.test/y?%78sec_token=ENC_SECRET&%58sec_src=ENC_SRC&keep=yes",
        "upper_url": "HTTPS://a.test/z?%78sec_token=UPPER_SECRET&ok=2",
        "mixed_url": "HtTpS://a.test/w?%78sec_token=MIXED_SECRET&ok=3",
    }
    cue_clean = xp.normalize_cue(dirty)
    raw_dump = json.dumps(cue_clean.raw, ensure_ascii=False)
    assert "SECRET_XSEC_EXTRA" not in raw_dump
    assert "SECRET_SIG" not in raw_dump
    assert "xsec_foo" not in raw_dump
    assert "ENC_SECRET" not in raw_dump
    assert "ENC_SRC" not in raw_dump
    assert "UPPER_SECRET" not in raw_dump
    assert "MIXED_SECRET" not in raw_dump
    assert "ok=1" in raw_dump and "keep=yes" in raw_dump
    assert "ok=2" in raw_dump and "ok=3" in raw_dump
