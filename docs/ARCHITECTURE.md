# comment-section-cuecraft：冻结架构与模块契约（经 Claude Opus 5.5 评审确认）

日期：2026-12-07　状态：**已冻结（v1）**　配套文档：[PRD](PRD.md)、[PLAN](PLAN.md)

---

## 1. 四条硬约束（全部落地为代码/测试防线）

1. **阶段 1 绝不发评、也不代写草稿**：
   - 分组粒度 `mode = "observe" | "assist"`，默认 `observe`；
   - 服务端与数据库双重强制：`observe` 模式下 `/api/draft` 返回 403，`observations` 表 CHECK 约束禁止 `phase='observe'` 带 `draft_id` 或 `draft_visible=1`；
   - 自动化防线测试 [test_anti_write_guard.py](../tests/test_anti_write_guard.py) 扫描全部 `src/` 源码，禁止出现 `/comment/post`、`Input.insertText`、`Input.dispatchKeyEvent`、`postApiSnsWebV1CommentPost`。
2. **自定义关键词分组**：
   - 每个 `[profiles.*]` 必须指定稳定 `slug`（`^[a-z0-9][a-z0-9-]{0,63}$`），数据库主键、Skill 目录和 `SKILL.md` 的 `name` 一律使用 `slug`，展示名可随意更改；
   - MVP 预置 `kaobian`（考编）、`liuxue-zexiao`（留学择校）、`bailing-ai`（白领AI教培）三组。
3. **独立仓库 + 预留 `social-listening-pipeline` 接口**：
   - `cues` 只存平台内容事实（主键 `(platform, note_id)`），并提供只读视图 `v_export_cues`（排除 `manual` 与临时凭证）；
   - `KnowledgeProvider` 优先通过 MCP stdio 调用姐妹项目 `search_videos` / `topic_brief`，SQLite 直连仅作兜底且严格锁定 `PRAGMA user_version == 4` + `?mode=ro`（即连即关）。
4. **少用 Token、数据不进仓库、遇风控持久冷却**：
   - `data_dir`、`skills_dir`、各分组 `skill_dir` 均强制校验位于代码仓库之外；`scripts/check_no_data.py` 拦截数据库、配置、Cookie、密钥、`xsec_token` 及图片缓存；
   - 触发 `RiskControl` / `LoginRequired` 写入 `risk_cooldowns` 持久冷却（默认 24 小时，除非显式 `--force`）；采集设单次搜索数、详情页数、连续失败数和超窗旧帖中止阈值。

---

## 2. 数据表契约（Schema v1，全外键）

已冻结在 [db.py](../src/comment_section_cuecraft/db.py)：
- `runs`：采集运行记录与停批原因（含 `filter_verified`、`detail_pages`、`stale_count`）。
- `cues`：平台内容事实（`origin, url, note_type, title, body, tags_json, author_*, published_at, likes, collects, comments_count, shares, raw_json`）；upsert 空值不覆盖非空旧值。
- `note_access`：小号会话临时 `xsec_token` 独立存表，不导出，**默认不拼入给主号打开原帖的链接**（规避跨账号关联风险）。
- `cue_images`：按 `(platform, note_id, idx)` 对齐图片 URL、本地相对路径、MIME、体积、SHA256 与 OCR 文本。
- `cue_comments`：已有热评及二级评论 `parent_id`、`rank`。
- `profile_cues`：`(profile_key, platform, note_id)` 分组队列状态（`new/filtered/expired/handled_elsewhere/drafted/handed_off/skipped`）与规则初筛打分。
- `observations`：只追加的旁观样本（`client_action_id UNIQUE` 幂等、`phase`、`draft_visible`、`supersedes_obs_id` 改稿链、CHECK 约束）；`v_effective_observations` 视图只暴露最新有效观察。
- `deliveries`：一条观察对应一条交接（`obs_id UNIQUE`、`posted_text`、`posted_comment_id`），支持同一主号跨分组自动标记 `handled_elsewhere`（不污染跳过负样本）。
- `visibility_checks`：只追加的公开可见抽检审计日志（`manual` / `small_account`）。
- `drafts`：阶段 2 草稿（强绑定 `skill_version_id NOT NULL`）。
- `skill_versions` & `risk_cooldowns`。

---

## 3. 并行实现分块契约（交给 Gemini 4 Carbon High）

骨架（`errors.py`, `models.py`, `interfaces.py`, `config.py`, `runner.py`, `throttle.py`, `llm_client.py`, `browser.py`, `db.py`）已冻结并验收通过，具体业务实现分为清晰互不冲突的模块：

1. **采集与初筛块**：
   - `sources/xiaohongshu_parse.py` & `sources/xiaohongshu.py`：真浏览器只读采集，`postData` 严格核验搜索筛选（未通过抛 `FilterNotApplied`、零入队），支持 `all/image/video`、图文图片提取、`rednote.com`、`known_ids` 预去重、`stale_abort_after` 连续超窗停词、`login` 小号扫码登录。
   - `sources/manual.py`：手工导入（支持识别真实链接 `note_id` 或纯文本 `platform="manual", note_id="m_<uuid>"`）。
   - `triage.py`：阶段 1 规则初筛（只打标签与排序权重、排除词入 `filtered` 分栏，不隐藏帖子不污染负样本）。
   - `collect.py`：采集编排（浏览器资料目录互斥锁 + 冷却期校验 + 预算控制 + 遇风控写入冷却即停 + 可选图片下载与 OCR）。
2. **图片缓存与读图块**：
   - `vision.py`：纯 `urllib` + `Referer: https://www.xiaohongshu.com/` 无 Cookie 安全下载（仅 HTTPS + host 白名单 + 逐跳重定向校验 + 5MB 分块限额 + JPEG/PNG/WEBP/GIF 魔数校验 + 服务端推导扩展名 + 相对路径落库）；`ImageTextReader` 后端支持 `local`（macOS Vision / 可选本地 OCR，无则降级提示）/ `llm`（视觉模型逐张对齐返回）/ `none`。
3. **本机工作台块**：
   - `workbench.py` + `ui/index.html` + `ui/app.js`：仅绑 `127.0.0.1`；所有请求校验 Host；读/写 `/api/*` 均走 POST + Origin + `X-Cuecraft-Token`；图片走 `GET /img/<platform>/<note_id>/<idx>?t=<token>`（按参数现拼路径 + CORP `same-origin` + `Sec-Fetch-Site`）；严格 CSP（无内联脚本、`img-src 'self' blob:`）；前端全用 `textContent` 防 XSS；`client_action_id` 幂等先写库再复制；`observe` 模式服务端强制 403 拒绝草稿。
4. **蒸馏、阶段 2 草稿、姐妹项目挂接与 CLI 块**：
   - `distill.py`：冷启动 & 修改 Diff 双模式蒸馏，全量 `<`/`>` 转全角防注入，规则截断 + 跳过原因分层采样，分隔块输出（`=== FILE: SKILL.md ===`），本地 `difflib` 算 Diff，提案与备份放 `data_dir/skill_history/<slug>/`，原子替换 + SHA256 校验回滚，范例脱敏。
   - `drafter.py`：阶段 2 草稿器（仅 `profile.mode == "assist"` 且已有 `applied` Skill 时运行），附带 `KnowledgeProvider` 证据与溯源提醒。
   - `integrations/social_listening.py`：MCP stdio 主通道（`initialize` → `notifications/initialized` → `tools/call`，独立排空 stderr、超时与进程树清理）+ SQLite `?mode=ro` 严格 v4 兜底（即连即关）。
   - `cli.py`：完整命令 wiring（`init / profiles / status / login / fetch / import-cue / read-images / ui / distill / rollback-skill / draft / check-visibility`）。
