# comment-section-cuecraft：架构与模块设计（待评审确认）

日期：2026-12-07　配套文档：[PRD](PRD.md)、[PLAN](PLAN.md)

本文档定义第一阶段 MVP（含阶段 2 草稿校正与 `social-listening-pipeline` 预留挂接）的完整模块边界、数据契约、风控与安全约束，供架构评审确认后冻结接口并进入具体实现。

---

## 1. 核心定位与非目标

- **阶段 1（默认运行模式 `mode = "observe"`）**：
  - 程序按自定义关键词分组（预置 `考编`、`留学择校`、`白领AI教培`，可任意增删）只读抓取小红书最新求助帖（同时支持图文与视频），拉取首图/配图与已有热评，并提取图内文字。
  - **AI 既不发评、也不代写草稿**；全部由人在本机工作台手工起草回复，复制后由主号在小红书原生端发出，AI 全程旁观落库。
  - 攒够人工回复与跳过样本后，运行 `cuecraft distill --profile <分组>` 提炼出第一版标准 `SKILL.md`（人审确认后才落盘并备份旧版）。
- **阶段 2（显式切入）**：有了经人审确认的 `SKILL.md` 后，才可运行 `cuecraft draft` 生成草稿；工作台展示草稿供人修改，记录 `AI 初稿 vs 人工终稿` Diff 继续迭代 Skill。
- **严守非目标**：本阶段仓库内**不包含任何自动发评、自动点赞或自动私信的写操作代码**。

---

## 2. 模块划分与依赖方向

```
src/comment_section_cuecraft/
├── errors.py            # 统一异常分层（RiskControl / LoginRequired / ItemUnavailable / ...）
├── models.py            # 统一数据模型（KeywordProfile / Cue / CueComment / Observation / Draft / ...）
├── interfaces.py        # 扩展协议（CueSource / ImageTextReader / KnowledgeProvider / SkillDistiller）
├── config.py            # TOML 配置加载与数据目录安全校验
├── runner.py            # 优雅停止信号、跨平台进程树终止、data_dir 互斥锁
├── throttle.py          # 单线程随机节流
├── llm_client.py        # 零依赖 OpenAI 兼容文本/视觉客户端（主备切换、防标签注入）
├── db.py                # SQLite WAL 存储、迁移、队列查询、状态机与幂等记录
├── browser.py           # 纯标准库 Chromium CDP 驱动（固定空闲调试端口、无 webdriver 标记、网络响应监听）
├── sources/
│   ├── xiaohongshu_parse.py  # 小红书纯函数解析（图文+视频卡片、详情、图片列表、评论、xsec_token）
│   ├── xiaohongshu.py        # 小红书只读 CDP 采集源（搜索筛选确认生效、防混排、完整风控识别、登录流程）
│   └── manual.py             # 手工导入单帖（CLI / WebUI 粘贴标题、正文、链接、图片文字）
├── vision.py            # 本地图片缓存（带安全 Referer）+ 视觉模型读图提取文字
├── triage.py            # 规则初筛（排除词/评论饱和度/时效性/明显广告降权）+ 可选 LLM 求助打分
├── collect.py           # 采集编排（互斥锁 + 节流 + 断点/去重 + 读图 + 初筛 + 遇风控即停）
├── workbench.py         # 本机 127.0.0.1 HTTP 工作台服务（Host/Origin/CSP/随机令牌鉴权 + 本地图片代理）
├── ui/
│   └── index.html       # 零构建单文件前端（旁观工作台：原帖+首图+识别文字+热评+纯手工回复/跳过/抽检/手工导入）
├── distill.py           # 旁观学习与 Diff 蒸馏器（阶段 1 冷启动 + 阶段 2 修改 Diff → SKILL.md 草案与回滚）
├── drafter.py           # 阶段 2 草稿生成器（加载 SKILL.md + references/ + 可选 KnowledgeProvider）
├── integrations/
│   └── social_listening.py   # 预留接口实现：只读打开 social-listening-pipeline SQLite（?mode=ro）或调用 MCP
└── cli.py               # cuecraft 统一命令行入口
```

---

## 3. 几个关键架构决策（请架构评审重点把关）

### 决策 A：内容表 `cues` 与分组队列表 `profile_cues` 是否拆分？
当前初步 `db.py` 把 `profile_name` 和 `triage_status` 直接放在 `cues` 表（主键 `(platform, note_id)`）。
**拟升级为两层表结构（Schema v2，或在尚未发版前直接定为 v1）**：
- `cues`：主键 `(platform, note_id)`，只存**平台内容事实**（`domain, url, note_type, title, body, image_urls_json, image_local_paths_json, image_texts_json, tags_json, author_id, author_name, published_at, likes, comments_count, xsec_token, xsec_source, token_observed_at, raw_json, first_seen_at, updated_at`）。完全与 `social-listening-pipeline` 的内容表同构，无业务工作流耦合。
- `profile_cues`：主键 `(profile_name, platform, note_id)`，存**某个分组/人设对该帖的处理状态**（`source_keyword, triage_status(new/filtered/drafted/approved/handed_off/skipped), triage_score, triage_reason, queued_at, updated_at`）。
- **收益**：同一条跨领域帖子（如同时命中「考编」和「白领AI教培」）不会互相覆盖状态，且未来多账号/多人设共用一个帖子库时天然支持。
- `observations`、`drafts`、`deliveries` 均带 `profile_name` 关联到 `(profile_name, platform, note_id)`。

### 决策 B：小红书搜索「按最新 + 图文不限 + 时间范围」防混排策略
`social-listening-pipeline` 原来的 `_only_videos()` 为了凑视频数量，把点筛选前后的所有卡片都混在一起收下。**在获客场景下这是 bug**：如果未确认筛选生效就把默认「综合」排序里的老爆款混进「最新」队列，会导致工作台排满半年前的帖子。
**设计方案**：
1. 打开 `/search_result?keyword=...` 后，先等页面就绪并检查验证/登录墙；
2. 仅当 `profile.sort_by != "comprehensive"` 或 `profile.note_type != "all"` 或 `profile.publish_time != "anytime"` 时，打开筛选面板并依次点击需要变更的选项（按可见中文标签定位，参照 `xiaohongshu-mcp` / `OpenCLI`）：
   - 排序依据：`latest` → `最新`，`comprehensive` → `综合`
   - 笔记类型：`all` → `不限`，`image` → `图文`，`video` → `视频`
   - 发布时间：`day` → `一天内`，`week` → `一周内`，`half_year` → `半年内`，`anytime` → `不限`
3. 点击筛选前**清空首屏混排卡片缓存**，并显式等待新发出的非 `superseded` 的 `/search/notes` 响应；若筛选面板未能成功点击或超时未返回筛选后响应，**显式报错或标注 `filter_applied=False` 停止本词（不静默把综合结果伪装成最新结果）**。
4. `card_refs` 放开 `normal`（图文）与 `video`（视频），按 `note_type` 参数过滤；跳过非笔记卡片（直播、热搜推荐词）。
5. 详情页 `_load` 保留图文笔记的 `desc`、`imageList`（按顺序取 `urlDefault / urlPre / infoList` 中最稳的高清 URL）、`tagList`、`time`、`interactInfo`、`xsecToken` 与一级评论（并填好二级评论 `parent_id` 如果有）。

### 决策 C：首图缓存与读图（Vision）链路
小红书图片 CDN 有防盗链（需 `Referer: https://www.xiaohongshu.com/`）且 URL 会过期。
- 采集时（或通过 `cuecraft read-images` 补跑）按单线程限速将前 `max_images_per_note`（默认 3 张，单张上限 5MB）下载到本地 `data_dir/images/<platform>/<note_id>/<idx>.<ext>`，仅校验图片 MIME/魔数并做路径白名单校验（严格匹配 `[0-9a-fA-F_-]+` 防路径穿越）。
- `vision.py` 从本地缓存图片转 base64 data URL 发给配置的 OpenAI 兼容视觉模型，要求严格输出 JSON：`{"texts": ["每张图上逐字提取的关键文字"], "summary": "一句话概括图片核心问题"}`。未配置 `llm.base_url` 时优雅跳过不报错，手工导入的 `image_texts` 照常显示。
- 工作台通过 `GET /api/images/<platform>/<note_id>/<idx>` 本地提供图片，不依赖外链防盗链，也不暴露磁盘任意路径。

### 决策 D：本机工作台（`workbench.py` + `ui/index.html`）安全与交互设计
- 仅绑定 `127.0.0.1`（默认随机或指定端口），启动生成 24 字节随机 `X-Cuecraft-Token` 注入 HTML `<meta>`：
  - 所有写接口（`POST`）强校验 `Host`、`Origin`（允许同源或无 Origin）和 `X-Cuecraft-Token`（常量时间比较）；
  - 响应头统一加 `Cache-Control: no-store`、`X-Content-Type-Options: nosniff`、`Referrer-Policy: no-referrer`、`X-Frame-Options: DENY`、`Content-Security-Policy`（禁止外站脚本与 iframe 嵌入）；
  - 所有用户/帖子文本在前端全部使用 `textContent` / DOM 安全构造，**严禁把帖子正文、评论或识别文字拼进 `innerHTML`**（彻底防来自小红书恶意帖子的存储型 XSS！）。
- `ui/index.html` 采用零构建原生 HTML + CSS + ES Module（或单文件内联），开箱即用无需 Node/npm，且容易测试。
- **阶段 1 严格约束**：工作台默认处于 `observe` 模式，右栏只显示干净的人工回复输入框 + 备注框 + 「复制并标记已交接」+「跳过原因快选」+「手工导入一条帖子」弹窗；在「已交接」列表支持一键回填公开可见抽检结果（`publicly_verified / shadowbanned / unknown`）。仅在存在 `draft` 记录且开启阶段 2 时才显示「采用草稿」按钮。

### 决策 E：Skill 蒸馏（`distill.py`）的冷启动与 Diff 双模式
- **模式 1（阶段 1 冷启动蒸馏）**：当目标分组还没有 `SKILL.md` 时，输入该分组的全部（或最近 N 条，默认最多 40 条）`observations`：
  - 正样本：`原帖标题 + 正文 + 图文字 + 热评 → 人工最终回复 + 人工备注`
  - 负样本：`原帖标题 + 正文 + 图文字 → 跳过原因 + 人工备注`
  - 大模型输出标准 JSON 草案：`{"summary": "...", "skill_markdown": "...（含 YAML frontmatter: name, description）...", "references": {"faq.md": "...", "examples.md": "..."}}`。
- **模式 2（阶段 2 修改 Diff 蒸馏）**：当已存在 `SKILL.md` 且有带 `draft_id` 的校正样本时，把 `(当前 SKILL.md, 多组 AI 初稿 vs 人工终稿 + 备注)` 送给大模型，聚焦归纳“反复被人工改掉的坏习惯与新增领域规则”，输出完整新版 `SKILL.md` 草案与统一文本 Diff。
- **安全落盘与回滚**：
  - 默认只打印摘要 + Unified Diff 并把草案写到 `skills_dir/<profile>/.proposals/<ts>.md`，**绝不静默覆盖现役 `SKILL.md`**；
  - 加 `--apply`（或人在终端/命令确认后）才先将旧 `SKILL.md` 备份到 `skills_dir/<profile>/.backups/<ts>/`，再原子替换（write temp + `os.replace`）并写入 `skill_versions` 表；
  - 提供 `cuecraft rollback-skill --profile <分组>` 一键回滚到上一备份版本。

### 决策 F：与 `social-listening-pipeline` 的只读挂接（`integrations/social_listening.py`）
- 配置段 `[social_listening]` 默认 `enabled = false`。
- 开启后支持两种方式（优先 `db_path`，其次 `mcp_command`）：
  1. **只读 SQLite 直连**：以 `file:<path>?mode=ro` 打开 `social-listening-pipeline` 的 `pipeline.db`，校验 `PRAGMA user_version >= 4` 和 `search_text` 表存在，执行字面检索返回 `EvidenceSnippet`（标题、博主、平台、发布日期、链接、命中摘录），**绝不写主库**；
  2. **MCP stdio 子进程调用**：按配置的 `mcp_command` 发送标准 JSON-RPC `initialize` + `tools/call` (`search_videos`) 解析结果。
- 阶段 2 `drafter.py` 注入证据时强制遵循 `social-listening-pipeline` 的溯源规则（标注平台/博主/日期/链接，且提醒政策数据待核实）。

---

## 4. 请架构评审重点确认的清单

1. **Schema 拆分**（`cues` + `profile_cues` vs 单表 `cues`）：是否确认拆成两表？主键、外键和索引有无遗漏？
2. **小红书筛选防混排与风控边界**：按最新/图文/时间窗口筛选时，点击失败是严格报错停词，还是允许降级告警？`xsec_token` 过期提示与打开原帖的降级体验是否足够？
3. **本地图片缓存 + Vision 读图**：下载图片走浏览器上下文还是 Python `urllib` + Referer？单帖图片上限、大小限制与防 SSRF/路径穿越边界是否严密？
4. **本机工作台安全与阶段 1 纯净性**：XSS/CSRF/Host 校验、零构建单文件 HTML、手工导入与公开可见回填交互是否合理？
5. **蒸馏与阶段 2 边界**：冷启动与 Diff 双模式提示词防注入（原帖内容用 `defuse_tag` 隔离）、备份回滚、`SKILL.md` 输出结构（兼容 WorkBuddy / Claude Code / Codex）有无盲点？
6. **与 `social-listening-pipeline` 挂接**：只读 SQLite v4 兼容策略和 `KnowledgeProvider` 接口是否足以支撑未来完整版打包？
