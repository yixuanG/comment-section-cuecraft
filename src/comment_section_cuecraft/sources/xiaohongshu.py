"""小红书只读真浏览器 CDP 采集源（实现 CueSource 协议）。

仅读取页面内嵌状态与页面自身发出的只读接口响应，绝不向平台发送任何写请求或键盘注入。
"""

from __future__ import annotations

import difflib
import json
import re
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any, Protocol
from urllib.parse import quote, urlparse

from .. import browser as browser_mod
from .. import runner
from ..config import Config
from ..errors import (
    BrowserError,
    CollectError,
    FilterNotApplied,
    ItemUnavailable,
    LoginRequired,
    RiskControl,
)
from ..models import (
    CueRef,
    FetchedCue,
    KeywordProfile,
    NoteAccess,
    SearchBatch,
)
from ..throttle import Throttle
from .xiaohongshu_parse import (
    HOME,
    PLATFORM,
    card_refs,
    extract_images,
    get,
    normalize_comments,
    normalize_cue,
    note_id_from,
    token_from,
    verify_search_post_data,
)

HOW_TO_LOGIN = "请运行 cuecraft login xiaohongshu，在打开的浏览器窗口里用小号扫码登录。"

RISK_STATUS = {403, 406, 429, 461, 471}
RISK_CODES = {300011, 300012, 300013, 300015, 300017, 300031}
LOGIN_CODES = {-100}
NEED_LOGIN_CODES = {-101}
LIMIT_WORDS = (
    "上限",
    "频繁",
    "限制",
    "验证",
    "账号异常",
    "频次异常",
    "环境异常",
    "访问异常",
)
RISK_TEXT = (
    "请通过验证",
    "访问频繁",
    "安全验证",
    "滑块",
    "操作频繁",
    "安全限制",
    "访问频次异常",
    "请求太频繁",
    "今日上限",
    "已达上限",
    "达到上限",
    "账号异常",
    "Security Verification",
    "Requests too frequent",
)
LOGIN_TEXT = ("登录后查看搜索结果",)
GONE_TEXT = (
    "笔记不存在",
    "已被删除",
    "已删除",
    "内容不存在",
    "违规",
    "仅作者可见",
    "私密笔记",
)
NO_ACCESS_TEXT = ("暂时无法浏览",)

MAX_SCROLLS = 300
IDLE_SCROLLS = 3
SCROLL_WAIT = 3.0
SEARCH_READY_POLLS = 8
COMMENT_BOXES = (".note-scroller", ".comments-container")

_OPEN_FILTER = """(() => {
  const f = document.querySelector(
    '.search-layout__top .filter, .filter.ai-chat-filter, div.filter, span.filter'
  );
  if (!f) return 'no-filter';
  for (const t of ['mouseover', 'mouseenter', 'mousemove'])
    f.dispatchEvent(new MouseEvent(t, {bubbles: true}));
  return 'opened';
})()"""

_SORT_OPTIONS: dict[str, tuple[str, ...]] = {
    "latest": ("最新", "最新排序"),
    "comprehensive": ("综合", "综合排序"),
}
_NOTE_TYPE_OPTIONS: dict[str, tuple[str, ...]] = {
    "all": ("不限", "全部"),
    "image": ("图文", "图文笔记"),
    "video": ("视频", "视频笔记"),
}
_PUBLISH_TIME_OPTIONS: dict[str, tuple[str, ...]] = {
    "day": ("一天内",),
    "week": ("一周内",),
    "half_year": ("半年内",),
    "anytime": ("不限",),
}

_STATE = (
    "(() => {{ const s = window.__INITIAL_STATE__ || {{}};"
    " const un = v => (v && v.value !== undefined) ? v.value"
    " : ((v && v._value !== undefined) ? v._value : v); return {expr}; }})()"
)

_PROMPT_TEXT = r"""(() => {
  const body = document.body;
  if (!body) return {page: '', skip: []};
  const mine = '.note-item, .comment-item, #detail-desc, .note-text';
  const skip = new Set(body.querySelectorAll(mine));
  const inline = [];
  for (const el of body.querySelectorAll('*')) {
    const style = getComputedStyle(el);
    if (parseFloat(style.opacity) !== 0 || style.display === 'contents') continue;
    if (/^(inline|ruby)/.test(style.display)) inline.push(el); else skip.add(el);
  }
  const path = el => {
    const steps = [];
    for (; el && el !== document.documentElement; el = el.parentElement) {
      let n = 1;
      for (let s = el.previousElementSibling; s; s = s.previousElementSibling) n++;
      steps.unshift(':nth-child(' + n + ')');
    }
    return [':root', ...steps].join('>');
  };
  const laidOut = el => {
    const range = document.createRange();
    range.selectNodeContents(el);
    return range.getClientRects().length > 0;
  };
  const read = () => {
    const out = [];
    for (const el of skip) {
      let p = el.parentElement;
      while (p && !skip.has(p)) p = p.parentElement;
      if (!p && laidOut(el) && el.innerText) out.push(el.innerText);
    }
    return {page: body.innerText || '', skip: out};
  };
  if (!inline.length) return read();
  const before = [...document.adoptedStyleSheets];
  try {
    const sheet = new CSSStyleSheet();
    for (const el of inline) {
      const p = path(el);
      sheet.insertRule(p + ',' + p + ' *{visibility:hidden!important;transition:none!important}');
    }
    document.adoptedStyleSheets = [...before, sheet];
    return read();
  } finally {
    document.adoptedStyleSheets = before;
  }
})()"""


def _pick_filter_js(group_label: str, option_labels: tuple[str, ...]) -> str:
    group_js = json.dumps(group_label, ensure_ascii=False)
    opts_js = json.dumps(list(option_labels), ensure_ascii=False)
    return (
        "(() => {"
        " const panel = document.querySelector('div.filter-panel, .filter-panel');"
        " if (!panel) return 'no-panel';"
        f" const wantGroup = {group_js}; const wantOpts = {opts_js};"
        " const visible = e => e.offsetParent !== null;"
        " const groups = [...panel.querySelectorAll('div.filters, .filters')];"
        " const matched = groups.filter(g => (g.innerText || '').includes(wantGroup));"
        " const scopes = matched.length ? matched : (wantGroup === '排序依据' ? [panel] : []);"
        " for (const scope of scopes) {"
        "   for (const opt of scope.querySelectorAll('*')) {"
        "     const txt = (opt.innerText || '').trim();"
        "     if (opt.children.length === 0 && wantOpts.includes(txt) && visible(opt)) {"
        "       opt.click();"
        "       return 'clicked';"
        "     }"
        "   }"
        " }"
        " return 'no-option';"
        "})()"
    )


class PageText:
    """识别平台自身提示文案，按出现次数扣除用户帖子/评论卡片中的同词，防止误报风控。"""

    def __init__(self, raw: Any) -> None:
        data = raw if isinstance(raw, dict) else {}
        self.page = self._tidy(data.get("page"))
        self.skip = [self._tidy(t) for t in data.get("skip") or []]

    @staticmethod
    def _tidy(text: Any) -> str:
        return re.sub(r"[^\S\n]+", " ", str(text or ""))

    def has(self, word: str) -> bool:
        return self.page.count(word) > sum(t.count(word) for t in self.skip)

    def first(self, words: tuple[str, ...]) -> str | None:
        return next((w for w in words if self.has(w)), None)


class PageLike(Protocol):
    def goto(self, url: str) -> str: ...
    def url(self) -> str: ...
    def eval_json(self, expression: str) -> Any: ...
    def text(self) -> str: ...
    def clear_responses(self, part: str = "") -> list[dict[str, Any]] | None: ...
    def responses(
        self, part: str, settle: float = 0.5, wait: float = 0.0
    ) -> list[dict[str, Any]]: ...
    def scroll(self, selector: str = "", pixels: int = 1600) -> bool | None: ...
    def wait(self, seconds: float) -> None: ...


def check_api(
    responses: list[dict[str, Any]],
    logged_in: bool = True,
    skip_replaced: bool = False,
) -> list[dict[str, Any]]:
    """检查页面接口响应是否命中风控、登录失效或错误；风控与登录信号始终优先抛出。"""
    usable: list[dict[str, Any]] = []
    failure: str | None = None
    for r in responses:
        status, body = r.get("status"), r.get("json")
        code = body.get("code") if isinstance(body, dict) else None
        if status in RISK_STATUS or code in RISK_CODES:
            raise RiskControl(f"小红书风控：接口返回{status}，代码{code}")
        if r.get("verify"):
            raise RiskControl(f"小红书风控：要求过验证（{str(r['verify'])[:20]}）")
        msg = str(body.get("msg") or "") if isinstance(body, dict) else ""
        if code == -1 and any(w in msg for w in LIMIT_WORDS):
            raise RiskControl(f"小红书风控：{msg[:60]}")
        if code in NEED_LOGIN_CODES and not logged_in:
            continue
        if status == 401 or code in LOGIN_CODES or code in NEED_LOGIN_CODES:
            raise LoginRequired(f"小红书登录已过期。{HOW_TO_LOGIN}")
        if isinstance(status, int) and status >= 400:
            failure = failure or f"小红书接口请求失败（状态{status}）"
        elif skip_replaced and r.get("canceled") and (r.get("superseded") or r.get("pre_cutoff")):
            continue
        elif not isinstance(status, int) or status == 0:
            failure = failure or f"小红书接口请求失败（状态{status}）"
        elif not isinstance(body, dict):
            failure = failure or "小红书接口的回应读不出来"
        elif body.get("success") is False or code not in (None, 0):
            failure = failure or f"小红书接口报错：代码{code} {msg[:60]}"
        else:
            usable.append(r)
    if failure:
        raise CollectError(failure)
    return usable


def said_more(responses: list[dict[str, Any]]) -> bool | None:
    """汇总一批列表响应中的 has_more 状态（最新请求优先）。"""
    latest: list[bool] = []
    older: list[bool] = []
    for r in responses:
        body = r.get("json")
        data = (body.get("data") if isinstance(body, dict) else None) or {}
        more = data.get("has_more")
        if isinstance(more, bool):
            (older if r.get("superseded") else latest).append(more)
    if latest:
        return any(latest)
    return True if any(older) else None


def _needs_non_default_filter(profile: KeywordProfile) -> bool:
    return (
        profile.sort_by != "comprehensive"
        or profile.note_type != "all"
        or profile.publish_time != "anytime"
    )


def _compact_for_match(text: str) -> str:
    return re.sub(r"\s+", "", text).lower()


class XiaohongshuSource:
    """小红书真浏览器只读线索采集源。"""

    platform = PLATFORM

    def __init__(self, page: PageLike, throttle: Throttle) -> None:
        self.page = page
        self.throttle = throttle
        self.origin = ""
        self.logged_in = False
        self._tokens: dict[str, tuple[str, str]] = {}
        self._last_comments_complete: dict[str, bool] = {}

    def _state(self, expr: str) -> Any:
        return self.page.eval_json(_STATE.format(expr=expr))

    def _check_page(self) -> None:
        path = urlparse(self.page.url()).path
        if path.startswith("/website-login/captcha"):
            raise RiskControl("小红书要求验证（验证码页）。请在浏览器过完验证并冷却后再试")
        if path.startswith("/website-login"):
            raise LoginRequired(f"小红书要求登录。{HOW_TO_LOGIN}")

    def _check_blocked_text(self) -> PageText:
        text = PageText(self.page.eval_json(_PROMPT_TEXT))
        if word := text.first(RISK_TEXT):
            raise RiskControl(f"小红书风控：页面提示「{word}」")
        if word := text.first(LOGIN_TEXT):
            raise LoginRequired(f"小红书要求登录：页面提示「{word}」。{HOW_TO_LOGIN}")
        return text

    def _go(self, url: str) -> str:
        final = self.page.goto(url)
        self.throttle.mark()
        self._check_page()
        return final

    def start(self) -> None:
        """首次打开 /explore 检测站点域名（xiaohongshu.com / rednote.com）与真实登录态。"""
        if self.origin:
            return
        final = self._go(f"{HOME}/explore")
        u = urlparse(final)
        self.origin = f"{u.scheme}://{u.netloc}" if u.scheme and u.netloc else HOME

        me = check_api(self.page.responses("/user/me"), logged_in=False)
        guest: bool | None = None
        for r in me:
            data = ((r.get("json") or {}).get("data")) or {}
            if isinstance(data, dict):
                if "guest" in data:
                    guest = bool(data["guest"])
                elif get(data, "userId", "user_id"):
                    guest = False

        if guest is None:
            info = self._state("un(s.user && s.user.userInfo)")
            if not isinstance(info, dict):
                self._check_blocked_text()
                info = {}
            if "guest" in info:
                guest = bool(info.get("guest", True))
            else:
                guest = not bool(get(info, "userId", "user_id"))

        self.logged_in = not guest
        self.throttle.wait()

    def _need_login(self, what: str) -> None:
        self.start()
        if not self.logged_in:
            raise LoginRequired(f"小红书{what}需要登录。{HOW_TO_LOGIN}")

    def _note_url(self, note_id: str, token: str, source: str) -> str:
        path = "/discovery/item/" if "rednote" in self.origin else "/explore/"
        url = f"{self.origin}{path}{note_id}"
        if token:
            src = quote(source or "pc_feed", safe="")
            url += f"?xsec_token={quote(token, safe='')}&xsec_source={src}"
        return url

    def _apply_and_verify_filters(
        self,
        profile: KeywordProfile,
        keyword: str,
    ) -> tuple[list[dict[str, Any]], dict[str, str], bool]:
        """先检查首屏响应是否命中风控/登录失效，再清空旧结果、点击目标筛选并严格核验 postData。"""
        check_api(
            self.page.responses("/search/notes", settle=0.0, wait=0.0),
            self.logged_in,
            skip_replaced=True,
        )
        self._check_page()
        cleared = self.page.clear_responses("/search/notes")
        if cleared:
            check_api(cleared, self.logged_in, skip_replaced=True)
            self._check_page()
        self.throttle.wait()

        steps: list[tuple[str, tuple[str, ...]]] = []
        if profile.sort_by != "comprehensive":
            steps.append(("排序依据", _SORT_OPTIONS[profile.sort_by]))
        if profile.note_type != "all":
            steps.append(("笔记类型", _NOTE_TYPE_OPTIONS[profile.note_type]))
        if profile.publish_time != "anytime":
            steps.append(("发布时间", _PUBLISH_TIME_OPTIONS[profile.publish_time]))

        try:
            opened = self.page.eval_json(_OPEN_FILTER)
            if opened != "opened":
                self._check_page()
                self._check_blocked_text()
                raise FilterNotApplied(
                    f"未找到小红书搜索筛选按钮（返回：{opened}，关键词：{keyword}）"
                )
            self.page.wait(0.6)
            for idx, (group_label, opt_labels) in enumerate(steps):
                if idx > 0:
                    self.page.wait(0.3)
                picked = self.page.eval_json(_pick_filter_js(group_label, opt_labels))
                if picked != "clicked":
                    self._check_page()
                    self._check_blocked_text()
                    raise FilterNotApplied(
                        f"点击筛选「{group_label} -> {opt_labels[0]}」失败（返回：{picked}）"
                    )
        except BrowserError as e:
            self._check_page()
            raise FilterNotApplied(f"操作搜索筛选面板时页面异常：{e}") from e
        finally:
            self.throttle.mark()

        cards: list[dict[str, Any]] = []
        applied: dict[str, str] = {}
        verified_resps: list[dict[str, Any]] = []

        for _ in range(SEARCH_READY_POLLS):
            self._check_page()
            raw_batch = self.page.responses("/search/notes", wait=1.0)
            self._check_page()
            checked = check_api(raw_batch, self.logged_in, skip_replaced=True)
            for r in checked:
                if r.get("pre_cutoff") or r.get("superseded"):
                    continue
                ok, app = verify_search_post_data(
                    str(r.get("post_data") or ""),
                    profile,
                    expected_keyword=keyword,
                )
                if not ok:
                    continue
                verified_resps.append(r)
                applied.update(app)
                data = (r.get("json") or {}).get("data") or {}
                cards.extend(data.get("items") or [])
            if verified_resps:
                self.throttle.mark()
                said = said_more(verified_resps)
                more = True if said is None else said
                return cards, applied, more

        self._check_page()
        self._check_blocked_text()
        raise FilterNotApplied(
            f"等待通过 postData 核验的搜索响应超时（关键词：{keyword}，"
            f"目标：{profile.sort_by}/{profile.note_type}/{profile.publish_time}）"
        )

    def _search_default_first_screen(
        self,
        profile: KeywordProfile,
        keyword: str,
    ) -> tuple[list[dict[str, Any]], dict[str, str], bool, bool]:
        """默认综合搜索（comprehensive + all + anytime）：读取首屏结果。"""
        cards: list[dict[str, Any]] = list(self._state("un(s.search && s.search.feeds)") or [])
        applied = {
            "sort_by": "comprehensive",
            "note_type": "all",
            "publish_time": "anytime",
        }
        for _ in range(SEARCH_READY_POLLS):
            self._check_page()
            got = check_api(self.page.responses("/search/notes", wait=1.0), self.logged_in)
            self._check_page()
            usable = [r for r in got if not r.get("pre_cutoff")]
            if usable:
                self.throttle.mark()
                for r in usable:
                    post_data = str(r.get("post_data") or "")
                    if post_data.strip():
                        ok, app = verify_search_post_data(
                            post_data,
                            profile,
                            expected_keyword=keyword,
                        )
                        if not ok:
                            raise FilterNotApplied("首屏搜索请求的筛选参数或关键词与默认配置不一致")
                        applied.update(app)
                    data = (r.get("json") or {}).get("data") or {}
                    cards.extend(data.get("items") or [])
                said = said_more(usable)
                if said is None:
                    return cards, applied, True, False
                return cards, applied, said, said
            if cards:
                return cards, applied, True, False
        return cards, applied, True, False

    def _scroll_search(
        self,
        profile: KeywordProfile,
        keyword: str,
        cards: list[dict[str, Any]],
        limit: int,
        *,
        needs_filter: bool,
    ) -> bool:
        """向下滚动翻页收集搜索卡片，返回是否确认到底（exhausted）。"""
        idle = 0
        for _ in range(MAX_SCROLLS):
            if len(card_refs(cards, note_type=profile.note_type)) >= limit:
                return False
            self.throttle.wait()
            moved = self.page.scroll("")
            raw_got = self.page.responses("/search/notes", wait=SCROLL_WAIT)
            self.throttle.mark()
            self._check_page()
            checked = check_api(raw_got, self.logged_in, skip_replaced=needs_filter)

            usable: list[dict[str, Any]] = []
            for r in checked:
                if r.get("pre_cutoff"):
                    continue
                if needs_filter:
                    if r.get("superseded"):
                        continue
                    ok, _ = verify_search_post_data(
                        str(r.get("post_data") or ""),
                        profile,
                        expected_keyword=keyword,
                    )
                    if not ok:
                        raise FilterNotApplied("搜索翻页请求的 postData 未通过筛选核验")
                elif str(r.get("post_data") or "").strip():
                    ok, _ = verify_search_post_data(
                        str(r.get("post_data") or ""),
                        profile,
                        expected_keyword=keyword,
                    )
                    if not ok:
                        raise FilterNotApplied("搜索翻页请求的 postData 未通过筛选或关键词核验")
                usable.append(r)
                data = (r.get("json") or {}).get("data") or {}
                cards.extend(data.get("items") or [])

            said = said_more(usable)
            if said is False:
                return True
            if len(card_refs(cards, note_type=profile.note_type)) >= limit:
                return False

            idle = 0 if usable else idle + 1
            if not usable:
                self._check_blocked_text()
            if idle >= IDLE_SCROLLS:
                why = "页面滚不动" if moved is False else "滚了也没有新的结果回来"
                raise CollectError(f"平台没有确认已经到底，且{why}，列表没有取全")
        raise CollectError(f"滚了{MAX_SCROLLS}次还没到底，列表没有取全")

    def search(self, profile: KeywordProfile, keyword: str, limit: int) -> SearchBatch:
        """按分组筛选条件搜索候选求助帖。非默认筛选未通过 postData 核验严格抛 FilterNotApplied。"""
        self._need_login("按关键词搜索")
        if limit <= 0:
            return SearchBatch(refs=[], filter_verified=True)

        self._go(f"{self.origin}/search_result?keyword={quote(keyword)}&source=web_explore_feed")
        needs_filter = _needs_non_default_filter(profile)

        if needs_filter:
            cards, applied, more = self._apply_and_verify_filters(profile, keyword)
        else:
            cards, applied, more, told = self._search_default_first_screen(profile, keyword)
            if not cards and more and not told:
                self._check_page()
                self._check_blocked_text()
                raise CollectError(
                    "搜索页没有读到结果，也没有收到平台「没有结果」的确认（可能未加载完或被拦截）"
                )

        exhausted = not more
        if more and len(card_refs(cards, note_type=profile.note_type)) < limit:
            exhausted = self._scroll_search(
                profile,
                keyword,
                cards,
                limit,
                needs_filter=needs_filter,
            )

        self._check_page()
        refs: list[CueRef] = []
        for r in card_refs(cards, note_type=profile.note_type)[:limit]:
            src = r.xsec_source or ("pc_search" if r.xsec_token else "")
            if r.xsec_token:
                self._tokens[r.note_id] = (r.xsec_token, src)
            refs.append(replace(r, xsec_source=src) if src != r.xsec_source else r)

        return SearchBatch(
            refs=refs,
            filter_verified=True,
            applied=applied,
            exhausted=exhausted,
        )

    def _scroll_comments(
        self,
        note_id: str,
        items: list[dict[str, Any]],
        top_n: int,
    ) -> bool:
        """滚动拉取更多评论；仅当平台明确返回 has_more=False 时返回 True。"""
        idle = 0
        for _ in range(MAX_SCROLLS):
            if len(normalize_comments(note_id, items)) >= top_n:
                return False
            self.throttle.wait()
            for selector in COMMENT_BOXES:
                self.page.scroll(selector)
            raw_got = self.page.responses("/comment/page", wait=0.0)
            self.throttle.mark()
            self._check_page()
            checked = check_api(raw_got, self.logged_in)
            for r in checked:
                data = (r.get("json") or {}).get("data") or {}
                items.extend(data.get("comments") or [])
            said = said_more(checked)
            if said is False:
                return True
            if len(normalize_comments(note_id, items)) >= top_n:
                return False
            idle = 0 if checked else idle + 1
            if idle >= IDLE_SCROLLS:
                return False
        return False

    def fetch(self, ref: CueRef | str, *, comments_top_n: int = 20) -> FetchedCue:
        """打开单条详情页，读取图文或视频笔记事实、配图清单、热评与临时访问凭证。"""
        self.start()
        if isinstance(ref, CueRef):
            note_id = note_id_from(ref.note_id) or ""
            token = ref.xsec_token
            source = ref.xsec_source
            raw_target = ref.note_id
        else:
            note_id = note_id_from(ref) or ""
            token, source = token_from(ref)
            raw_target = ref

        if note_id and not token:
            token, source = self._tokens.get(note_id, ("", ""))

        if note_id:
            final = self._go(self._note_url(note_id, token, source))
        else:
            final = self._go(raw_target)
            note_id = note_id_from(final) or ""
            f_tok, f_src = token_from(final)
            token = token or f_tok
            source = source or f_src
            if not note_id:
                raise ItemUnavailable("这个链接不是一条笔记")

        entry = self._state(f"((s.note && s.note.noteDetailMap) || {{}})[{note_id!r}] || null")
        api = check_api(self.page.responses("/comment/page"), self.logged_in)
        note = (entry or {}).get("note") if isinstance(entry, dict) else None
        note_dict = note if isinstance(note, dict) else {}

        if not get(note_dict, "noteId", "note_id"):
            text = self._check_blocked_text()
            if text.first(GONE_TEXT):
                raise ItemUnavailable("笔记已删除或不公开")
            blocked = urlparse(final).path.startswith("/404") or bool(text.first(NO_ACCESS_TEXT))
            if blocked and not token:
                raise CollectError(
                    "该链接缺少访问凭证（xsec_token），小红书拒绝直接打开；请使用带凭证链接"
                )
            if blocked:
                raise ItemUnavailable("笔记打不开（已删除、不公开，或访问凭证已过期）")
            raise CollectError("页面里没有找到这条笔记的数据")

        now = int(time.time())
        origin_host = urlparse(self.origin).netloc or "www.xiaohongshu.com"
        cue = normalize_cue(note_dict, origin=origin_host, fetched_at=now)
        images = extract_images(note_dict)

        comments_box = (entry.get("comments") if isinstance(entry, dict) else None) or {}
        items: list[dict[str, Any]] = list(comments_box.get("list") or [])
        has_more: bool | None = None
        if isinstance(comments_box.get("hasMore"), bool):
            has_more = comments_box["hasMore"]
        elif isinstance(comments_box.get("has_more"), bool):
            has_more = comments_box["has_more"]
        for r in api:
            data = (r.get("json") or {}).get("data") or {}
            items.extend(data.get("comments") or [])
            if isinstance(data.get("has_more"), bool):
                has_more = data["has_more"]

        all_comments = normalize_comments(note_id, items, fetched_at=now)
        if comments_top_n <= 0:
            comments_complete = (has_more is False) and len(all_comments) == 0
            comments = []
        elif has_more is True:
            if len(all_comments) < comments_top_n:
                exhausted = self._scroll_comments(note_id, items, comments_top_n)
                all_comments = normalize_comments(note_id, items, fetched_at=now)
                comments_complete = exhausted and len(all_comments) <= comments_top_n
            else:
                comments_complete = False
            comments = all_comments[:comments_top_n]
        elif has_more is False:
            comments_complete = len(all_comments) <= comments_top_n
            comments = all_comments[:comments_top_n]
        else:
            # 平台未给出任何 has_more/hasMore 完结信号时，绝不断言评论已查全
            comments_complete = False
            comments = all_comments[:comments_top_n]

        self._last_comments_complete[cue.note_id] = comments_complete
        if note_id:
            self._last_comments_complete[note_id] = comments_complete

        resolved_token = token or str(get(note_dict, "xsecToken", "xsec_token") or "")
        resolved_source = source or ("pc_feed" if resolved_token else "")
        if resolved_token:
            self._tokens[note_id] = (resolved_token, resolved_source)
            access: NoteAccess | None = NoteAccess(
                xsec_token=resolved_token,
                xsec_source=resolved_source,
                observed_at=now,
            )
        else:
            access = None

        return FetchedCue(cue=cue, images=images, comments=comments, access=access)

    def check_comment_visibility(
        self,
        ref: CueRef,
        target_text: str,
        *,
        expected_comment_id: str = "",
        max_comments: int = 80,
    ) -> tuple[str, str, float]:
        """纯只读抽检：用小号视角打开原帖，核对目标评论是否公开可见。"""
        want_cid = expected_comment_id.strip()
        norm_target = _compact_for_match(target_text)
        if not want_cid and not norm_target:
            return "unknown", "", 0.0

        prior_nid = note_id_from(ref.note_id) or ref.note_id
        self._last_comments_complete.pop(prior_nid, None)

        try:
            fetched = self.fetch(ref, comments_top_n=max(1, max_comments))
        except ItemUnavailable:
            return "note_gone", "", 0.0
        except (CollectError, BrowserError):
            return "unknown", "", 0.0

        complete = self._last_comments_complete.get(
            fetched.cue.note_id, self._last_comments_complete.get(prior_nid, False)
        )
        if want_cid:
            for c in fetched.comments:
                if c.comment_id == want_cid:
                    return "visible", c.comment_id, 1.0
            return ("not_found", "", 0.0) if complete else ("unknown", "", 0.0)

        best_sim = 0.0
        best_id = ""
        is_substring_hit = False

        if norm_target:
            for c in fetched.comments:
                norm_c = _compact_for_match(c.text)
                if not norm_c:
                    continue
                if norm_target == norm_c:
                    return "visible", c.comment_id, 1.0
                ratio = difflib.SequenceMatcher(None, norm_target, norm_c).ratio()
                sub_hit = norm_target in norm_c or (
                    len(norm_c) >= max(8, int(len(norm_target) * 0.7)) and norm_c in norm_target
                )
                sim = max(ratio, 0.9) if sub_hit else ratio
                if sim > best_sim:
                    best_sim = sim
                    best_id = c.comment_id
                    is_substring_hit = is_substring_hit or sub_hit
                elif sub_hit:
                    is_substring_hit = True
                    if not best_id:
                        best_id = c.comment_id

        rounded = round(best_sim, 4)
        if is_substring_hit or best_sim >= 0.82:
            return "visible", best_id, rounded

        complete = self._last_comments_complete.get(fetched.cue.note_id, False)
        if not complete:
            return "unknown", "", rounded
        return "not_found", "", rounded


def login_xiaohongshu(
    cfg: Config,
    *,
    input_fn: Callable[..., Any] = input,
    log: Callable[[str], None] = print,
) -> bool:
    """获取浏览器资料目录互斥锁，打开有界面浏览器供小号扫码登录，核验后优雅关闭落盘。"""
    with runner.exclusive_lock(cfg.browser_lock_path(PLATFORM), label="小红书登录"):
        binary = browser_mod.find_browser(cfg.browser.path)
        opened = browser_mod.launch(
            binary,
            cfg.browser_profile_dir(PLATFORM),
            headless=False,
            track="/api/sns/web/",
        )
        try:
            opened.page.goto(f"{HOME}/explore")
            log("浏览器窗口已打开。请务必使用【采集专用小号】扫码登录小红书（切勿登录发评主号）。")
            log("登录完成后回到终端按回车继续核验……")
            input_fn()
            checker = XiaohongshuSource(opened.page, Throttle(0, 0, sleep=lambda _: None))
            checker.start()
            if checker.logged_in:
                log(f"小号登录态核验通过（站点：{checker.origin}）。")
                return True
            log("尚未检测到有效登录态，请重新运行 cuecraft login xiaohongshu。")
            return False
        finally:
            opened.close()
