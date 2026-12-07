"""手工导入、确定性规则初筛与采集编排（冷却、预去重、超窗停词、预算控制、风控停批）单元测试。"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from comment_section_cuecraft import collect, db, triage
from comment_section_cuecraft.config import Config, Limits
from comment_section_cuecraft.errors import (
    CollectError,
    FilterNotApplied,
    ItemUnavailable,
    LoginRequired,
    RiskControl,
)
from comment_section_cuecraft.models import (
    Cue,
    CueComment,
    CueImage,
    CueRef,
    FetchedCue,
    KeywordProfile,
    NoteAccess,
    SearchBatch,
)
from comment_section_cuecraft.sources.manual import import_manual_cue


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    c = db.connect(tmp_path / "cuecraft.db")
    db.init(c)
    yield c
    c.close()


def _make_cfg(tmp_path: Path, **limit_overrides: int | float) -> Config:
    base = Limits(delay_min_seconds=0.0, delay_max_seconds=0.0, **limit_overrides)
    return Config(data_dir=tmp_path / "data", skills_dir=tmp_path / "skills", limits=base)


def _cue(
    note_id: str,
    *,
    title: str = "求助！！怎么选",
    body: str = "请问大家这两个方向哪个更推荐？",
    published_at: int | None = None,
    comments_count: int | None = 2,
    note_type: str = "image",
) -> Cue:
    return Cue(
        platform="xiaohongshu",
        note_id=note_id,
        url=f"https://www.xiaohongshu.com/explore/{note_id}",
        origin="www.xiaohongshu.com",
        note_type=note_type,
        title=title,
        body=body,
        published_at=published_at,
        comments_count=comments_count,
    )


# ---------- 1. 手工导入（sources/manual.py） ----------


def test_manual_import_xhs_url_vs_plain_text(conn: sqlite3.Connection) -> None:
    prof = KeywordProfile(name="留学择校", slug="liuxue-zexiao")
    nid = "691000000000000000000099"
    raw_url = f"https://www.xiaohongshu.com/explore/{nid}?xsec_token=TK_M1&xsec_source=pc_share"

    # 1) 真实链接 -> platform='xiaohongshu', canonical url 不带 token，token 独立进 note_access
    platform, got_id, is_new = import_manual_cue(
        conn,
        prof,
        url=raw_url,
        title="SIM 课程选哪个",
        body="背诵多还是计算多？",
        image_texts=("首图：DIB vs DAC 课程大纲", "  "),
        comments=("热心学姐：最友好的是 DMS",),
        author_name="求助同学",
    )
    assert (platform, got_id, is_new) == ("xiaohongshu", nid, True)

    detail = db.get_cue_detail(conn, prof.slug, "xiaohongshu", nid)
    assert detail is not None
    assert detail["cue"]["url"] == f"https://www.xiaohongshu.com/explore/{nid}"
    assert "xsec_token" not in detail["cue"]["url"]
    assert len(detail["images"]) == 1
    assert detail["images"][0]["ocr_status"] == "ok"
    assert detail["images"][0]["ocr_backend"] == "manual"
    assert "DIB vs DAC" in detail["images"][0]["ocr_text"]
    assert len(detail["comments"]) == 1

    access = conn.execute(
        "SELECT xsec_token, xsec_source FROM note_access "
        "WHERE platform='xiaohongshu' AND note_id=?",
        (nid,),
    ).fetchone()
    assert (access["xsec_token"], access["xsec_source"]) == ("TK_M1", "pc_share")

    # 同一分组重复导入同一帖子 -> is_new_in_queue=False
    _, _, is_new_again = import_manual_cue(conn, prof, url=raw_url, title="SIM 课程选哪个")
    assert is_new_again is False

    # 2) 纯文本无小红书链接 -> platform='manual', note_id='m_<16位hex>'，且不进 v_export_cues
    p2, m_id, is_new2 = import_manual_cue(
        conn,
        prof,
        body="没有链接的纯文本求助：在职备考每天两小时怎么安排？",
    )
    assert p2 == "manual" and m_id.startswith("m_") and len(m_id) == 18 and is_new2 is True
    exported = conn.execute("SELECT platform, note_id FROM v_export_cues").fetchall()
    assert [(r["platform"], r["note_id"]) for r in exported] == [("xiaohongshu", nid)]

    # 3) 空输入拒绝
    with pytest.raises(ValueError, match="至少需要"):
        import_manual_cue(conn, prof, title="  ", body="", image_texts=())


# ---------- 2. 确定性规则初筛（triage.py） ----------


def test_triage_time_windows_exclude_words_and_ranking(conn: sqlite3.Connection) -> None:
    now = 1_800_000_000
    assert triage.is_expired(now - 35 * 3600, "day", now=now) is False
    assert triage.is_expired(now - 37 * 3600, "day", now=now) is True
    assert triage.is_expired(now - 8 * 86400, "week", now=now) is False
    assert triage.is_expired(now - 10 * 86400, "week", now=now) is True
    assert triage.is_expired(now - 190 * 86400, "half_year", now=now) is False
    assert triage.is_expired(now - 200 * 86400, "half_year", now=now) is True
    assert triage.is_expired(now - 999 * 86400, "anytime", now=now) is False
    assert triage.is_expired(None, "day", now=now) is False

    prof = KeywordProfile(
        name="白领AI",
        slug="bailing-ai",
        exclude=("免费领课", "AI训练营"),
        publish_time="week",
    )

    # 1) 超窗 -> expired (-10.0)
    expired_cue = _cue("1" * 24, published_at=now - 12 * 86400)
    r_exp = triage.evaluate_cue(prof, expired_cue, now=now)
    assert (r_exp.status, r_exp.score) == ("expired", -10.0)

    # 2) 命中排除词（含图片文字全角大小写变体「ａｉ训练营」）-> filtered (-5.0)，不写 skip 样本
    ad_cue = _cue("2" * 24, title="打工人提效分享", body="看图了解详情", published_at=now - 3600)
    r_flt = triage.evaluate_cue(prof, ad_cue, image_texts=["限时福利：ＡＩ训练营火热报名"], now=now)
    assert r_flt.status == "filtered" and r_flt.score == -5.0
    assert "AI训练营" in r_flt.reason

    # 3) 正常求助帖打分排序：高意向低评新帖 > 普通高评老帖
    hot_help = _cue(
        "3" * 24,
        title="求助！！职场零基础学 AI 怎么入门？",
        body="纠结要不要报班，求推荐工具和对比思路？",
        published_at=now - 2 * 3600,
        comments_count=2,
    )
    crowded_old = _cue(
        "4" * 24,
        title="日常办公记录",
        body="今天试了一下几个工具",
        published_at=now - 5 * 86400,
        comments_count=68,
    )
    r_high = triage.evaluate_cue(prof, hot_help, now=now)
    r_low = triage.evaluate_cue(prof, crowded_old, now=now)
    assert r_high.status == "new" and r_low.status == "new"
    assert r_high.score > r_low.score

    # 验证 filtered 仅进分栏，observations 表零负样本污染
    db.upsert_cue(conn, ad_cue)
    db.enqueue(
        conn,
        prof.slug,
        ad_cue.platform,
        ad_cue.note_id,
        status=r_flt.status,
        triage_score=r_flt.score,
        triage_reason=r_flt.reason,
    )
    assert len(db.queue(conn, prof.slug, status="filtered")) == 1
    assert conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 0


# ---------- 3. 采集编排（collect.py） ----------


class ScriptedSource:
    """可编程假采集源：记录搜索与详情页打开调用，绝不触网。"""

    platform = "xiaohongshu"

    def __init__(
        self,
        *,
        on_search: Callable[[KeywordProfile, str, int], SearchBatch],
        on_fetch: Callable[[CueRef, int], FetchedCue],
    ) -> None:
        self._on_search = on_search
        self._on_fetch = on_fetch
        self.searched: list[str] = []
        self.fetched: list[str] = []

    def search(self, profile: KeywordProfile, keyword: str, limit: int) -> SearchBatch:
        self.searched.append(keyword)
        return self._on_search(profile, keyword, limit)

    def fetch(self, ref: CueRef, *, comments_top_n: int = 20) -> FetchedCue:
        self.fetched.append(ref.note_id)
        return self._on_fetch(ref, comments_top_n)


def _ref(nid: str, token: str = "TK1") -> CueRef:
    return CueRef(
        platform="xiaohongshu",
        note_id=nid,
        xsec_token=token,
        xsec_source="pc_search",
        card_type="image",
    )


def test_collect_cooldown_blocks_unless_forced(conn: sqlite3.Connection, tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    prof = KeywordProfile(name="考编", slug="kaobian", keywords=("考编 求助",))
    nid = "a" * 24

    db.set_cooldown(conn, "xiaohongshu", int(time.time()) + 7200, "触发滑块验证")
    logs: list[str] = []
    src = ScriptedSource(
        on_search=lambda p, kw, lim: SearchBatch(refs=[_ref(nid)], filter_verified=True),
        on_fetch=lambda r, n: FetchedCue(cue=_cue(r.note_id, published_at=int(time.time()) - 60)),
    )

    # 未带 --force：立即拦截，零搜索，给出解锁时间与 --force 提示
    s_blocked = collect.run_fetch(conn, cfg, prof, source=src, log=logs.append)
    assert s_blocked.exit_code == 3
    assert s_blocked.runs == 0 and src.searched == []
    assert "--force" in s_blocked.stopped_reason and "解锁时间" in s_blocked.stopped_reason

    # 带 force=True：允许穿透执行
    s_forced = collect.run_fetch(conn, cfg, prof, source=src, force=True, log=logs.append)
    assert s_forced.exit_code == 0
    assert s_forced.runs == 1 and s_forced.new_cues == 1 and s_forced.enqueued == 1


def test_collect_known_ids_dedup_filter_unverified_and_image_hook(
    conn: sqlite3.Connection,
    tmp_path: Path,
) -> None:
    cfg = _make_cfg(tmp_path)
    prof = KeywordProfile(
        name="考编",
        slug="kaobian",
        keywords=("坏筛选词", "好筛选词"),
        exclude=("卖课",),
        publish_time="week",
    )
    known_id = "1" * 24
    fresh_id = "2" * 24
    gone_id = "3" * 24
    now = int(time.time())

    # 预入库一条老帖（另一分组），验证 known_ids 绝不重开详情页且更新 token 并入当前分组队列
    db.upsert_cue(conn, _cue(known_id, published_at=now - 600))
    db.save_access(conn, "xiaohongshu", known_id, NoteAccess("OLD_TK", "pc_feed", now - 1000))

    def _search(p: KeywordProfile, kw: str, lim: int) -> SearchBatch:
        if kw == "坏筛选词":
            raise FilterNotApplied("postData 缺少一周内筛选")
        return SearchBatch(
            refs=[_ref(known_id, "NEW_TK"), _ref(gone_id, "TK_G"), _ref(fresh_id, "TK_F")],
            filter_verified=True,
        )

    def _fetch(r: CueRef, top_n: int) -> FetchedCue:
        if r.note_id == gone_id:
            raise ItemUnavailable("笔记已删除")
        return FetchedCue(
            cue=_cue(r.note_id, title="备考资料分享", body="详见首图", published_at=now - 300),
            images=[CueImage(idx=0, url="https://sns-webpic-qc.xhscdn.com/ex/1.webp")],
            comments=[
                CueComment(
                    platform="xiaohongshu",
                    note_id=r.note_id,
                    comment_id="c1",
                    text="蹲一个解答",
                )
            ],
            access=NoteAccess(r.xsec_token, "pc_search", now),
        )

    # image_hook 模拟读图识别出排除词「卖课」-> 自动更新初筛为 filtered
    def _hook(c: sqlite3.Connection, _cfg: Config, cue: Cue, images: list[CueImage]) -> None:
        db.save_images(
            c,
            cue.platform,
            cue.note_id,
            [
                CueImage(
                    idx=0,
                    url=images[0].url,
                    ocr_text="名师一对一卖课辅导",
                    ocr_backend="local",
                    ocr_status="ok",
                )
            ],
        )

    src = ScriptedSource(on_search=_search, on_fetch=_fetch)
    s = collect.run_fetch(conn, cfg, prof, source=src, image_hook=_hook, log=lambda _: None)

    assert s.exit_code == 0
    assert s.runs == 2
    assert s.skipped_known == 1
    assert src.fetched == [gone_id, fresh_id]  # known_id 绝未打开详情页！
    assert s.detail_pages == 2
    assert s.new_cues == 1
    assert s.enqueued == 2
    assert s.filtered == 1

    runs = conn.execute(
        "SELECT keyword, status, filter_verified FROM runs ORDER BY run_id"
    ).fetchall()
    assert [(r["keyword"], r["status"], r["filter_verified"]) for r in runs] == [
        ("坏筛选词", "filter_unverified", 0),
        ("好筛选词", "ok", 1),
    ]
    tok_row = conn.execute(
        "SELECT xsec_token FROM note_access WHERE platform='xiaohongshu' AND note_id=?",
        (known_id,),
    ).fetchone()
    assert tok_row["xsec_token"] == "NEW_TK"

    q_row = conn.execute(
        "SELECT status, triage_reason FROM profile_cues WHERE profile_key=? AND note_id=?",
        (prof.slug, fresh_id),
    ).fetchone()
    assert q_row["status"] == "filtered" and "卖课" in q_row["triage_reason"]


def test_collect_stale_abort_after_stops_current_keyword_and_continues(
    conn: sqlite3.Connection,
    tmp_path: Path,
) -> None:
    cfg = _make_cfg(tmp_path, stale_abort_after=2)
    prof = KeywordProfile(
        name="考编",
        slug="kaobian",
        keywords=("超窗词", "正常词"),
        publish_time="day",
    )
    now = int(time.time())
    old_ts = now - 10 * 86400
    s1, s2, s3, ok_id = "a" * 24, "b" * 24, "c" * 24, "d" * 24

    src = ScriptedSource(
        on_search=lambda p, kw, lim: SearchBatch(
            refs=[_ref(s1), _ref(s2), _ref(s3)] if kw == "超窗词" else [_ref(ok_id)],
            filter_verified=True,
        ),
        on_fetch=lambda r, n: FetchedCue(
            cue=_cue(r.note_id, published_at=now - 600 if r.note_id == ok_id else old_ts)
        ),
    )
    s = collect.run_fetch(conn, cfg, prof, source=src, log=lambda _: None)

    assert s.exit_code == 0
    assert s.runs == 2
    # s3 因连续 2 条超窗被提前截断，未打开详情页；第二个词 ok_id 正常采集
    assert src.fetched == [s1, s2, ok_id]
    assert s.expired == 2

    r1 = conn.execute("SELECT stale_count, stop_reason FROM runs WHERE keyword='超窗词'").fetchone()
    assert r1["stale_count"] == 2 and "时间窗口" in r1["stop_reason"]


def test_collect_search_and_detail_page_budgets(conn: sqlite3.Connection, tmp_path: Path) -> None:
    # 1) 搜索次数预算上限 max_searches_per_run=1
    cfg_s = _make_cfg(tmp_path / "s", max_searches_per_run=1)
    prof = KeywordProfile(name="考编", slug="kaobian", keywords=("词1", "词2", "词3"))
    n1 = "1" * 24
    src_s = ScriptedSource(
        on_search=lambda p, kw, lim: SearchBatch(refs=[_ref(n1)], filter_verified=True),
        on_fetch=lambda r, n: FetchedCue(cue=_cue(r.note_id, published_at=int(time.time()) - 60)),
    )
    sum_s = collect.run_fetch(conn, cfg_s, prof, source=src_s, log=lambda _: None)
    assert sum_s.runs == 1 and src_s.searched == ["词1"]
    assert "搜索次数预算上限" in sum_s.stopped_reason

    # 2) 详情页预算上限 max_detail_pages_per_run=2 -> runs.status='budget' 停批
    conn2 = db.connect(tmp_path / "d" / "cuecraft.db")
    db.init(conn2)
    try:
        cfg_d = _make_cfg(tmp_path / "d", max_detail_pages_per_run=2)
        ids = ["2" * 24, "3" * 24, "4" * 24]
        src_d = ScriptedSource(
            on_search=lambda p, kw, lim: SearchBatch(
                refs=[_ref(i) for i in ids], filter_verified=True
            ),
            on_fetch=lambda r, n: FetchedCue(
                cue=_cue(r.note_id, published_at=int(time.time()) - 60)
            ),
        )
        sum_d = collect.run_fetch(conn2, cfg_d, prof, source=src_d, log=lambda _: None)
        assert sum_d.detail_pages == 2
        assert src_d.fetched == ids[:2]
        run_row = conn2.execute("SELECT status, detail_pages FROM runs").fetchone()
        assert (run_row["status"], run_row["detail_pages"]) == ("budget", 2)
    finally:
        conn2.close()


@pytest.mark.parametrize(
    "exc, expected_status, expected_code",
    [
        (RiskControl("触发 461 验证码"), "stopped_risk", 3),
        (LoginRequired("小号登录态已过期"), "stopped_login", 2),
    ],
)
def test_collect_risk_and_login_immediately_stop_and_persist_cooldown(
    tmp_path: Path,
    exc: Exception,
    expected_status: str,
    expected_code: int,
) -> None:
    c = db.connect(tmp_path / f"{expected_status}.db")
    db.init(c)
    try:
        cfg = _make_cfg(tmp_path, risk_cooldown_hours=24.0)
        prof = KeywordProfile(name="考编", slug="kaobian", keywords=("词1", "词2"))

        def _fail_fetch(r: CueRef, n: int) -> FetchedCue:
            raise exc

        src = ScriptedSource(
            on_search=lambda p, kw, lim: SearchBatch(refs=[_ref("a" * 24)], filter_verified=True),
            on_fetch=_fail_fetch,
        )
        s = collect.run_fetch(c, cfg, prof, source=src, log=lambda _: None)
        assert s.exit_code == expected_code
        assert s.runs == 1 and src.searched == ["词1"]  # 立即停批，绝不跑词2

        run_row = c.execute("SELECT status FROM runs").fetchone()
        assert run_row["status"] == expected_status

        cd = db.active_cooldown(c, "xiaohongshu")
        assert cd is not None and cd["until"] > int(time.time()) + 20 * 3600
    finally:
        c.close()


def test_collect_stops_after_max_consecutive_failures_and_ignores_image_hook_error(
    conn: sqlite3.Connection,
    tmp_path: Path,
) -> None:
    cfg = _make_cfg(tmp_path, max_consecutive_failures=2)
    prof = KeywordProfile(name="考编", slug="kaobian", keywords=("词1",))
    ids = ["a" * 24, "b" * 24, "c" * 24, "d" * 24]
    now = int(time.time())

    def _fetch(r: CueRef, n: int) -> FetchedCue:
        if r.note_id == ids[0]:
            return FetchedCue(cue=_cue(r.note_id, published_at=now - 60))
        raise CollectError("页面结构加载超时")

    def _broken_hook(*_args: object) -> None:
        raise RuntimeError("模拟单条 OCR 崩溃")

    src = ScriptedSource(
        on_search=lambda p, kw, lim: SearchBatch(refs=[_ref(i) for i in ids], filter_verified=True),
        on_fetch=_fetch,
    )
    s = collect.run_fetch(conn, cfg, prof, source=src, image_hook=_broken_hook, log=lambda _: None)
    # ids[0] 成功（image_hook 抛错被安全忽略），ids[1]+ids[2] 连续 2 次失败停批，ids[3] 不再打开
    assert s.new_cues == 1
    assert src.fetched == ids[:3]
    assert s.exit_code == 1
    run_row = conn.execute("SELECT status FROM runs").fetchone()
    assert run_row["status"] == "error"
