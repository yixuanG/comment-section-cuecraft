# comment-section-cuecraft：需求文档（PRD）

日期：2026-12-07　配套文档：[开发计划](PLAN.md)

## 1. 一句话

帮垂直领域专家按自定义关键词找出小红书上正在求助的最新帖子（含图文与首图文字）；**第一阶段由人手工起草并在原生端回复、AI 在一旁全程旁观学习，把人的回复内容和回复风格蒸馏成可复用的 `SKILL.md`**；第二阶段再切到 AI 打草稿 + 人工校正。

## 2. 为什么这么做（以及为什么第一阶段不让 AI 写和发）

在小红书通过评论区专业答疑自然获客，核心难点不是“把评论发出去”，而是两件事：
1. **找得准、来得早**：求助帖绝大多数是图文帖，很多关键信息（例如具体课程名、院校、题型）甚至只写在封面图上、正文里一笔带过；而且只有发布不久、评论还没被答透的帖子值得回。
2. **回得像真人专家、且不被吞评**：冷启动直接让大模型写，往往满嘴套话、信息不准或带硬广味；直接用脚本自动发评，既触发平台风控与服务条款风险，也容易出现“自己能看见、别人看不见”的吞评。

因此本工具刻意分成三个阶段演进：

| 阶段 | 程序做什么 | 人做什么 | AI 做什么 | 阶段目标 |
|---|---|---|---|---|
| **阶段 1：旁观学习（MVP）** | 按关键词用小号只读找新帖、读首图文字、拉热评、排进本机队列 | 手工起草回复，复制后用主号在小红书原生端发出；不值得回的顺手点跳过 | **既不发评、也不代写草稿**；全程旁观记录每条样本，攒够 20～30 条后提炼出第一版 `SKILL.md` | 验证求助帖命中率、公开可见率、主页转化，并得到第一版贴合你风格的 Skill |
| **阶段 2：草稿校正** | 同上，并展示 AI 草稿与修改差异 | 审核并修改 AI 草稿，依然手动原生发评 | 按当前 `SKILL.md` 出草稿；定期从「AI 初稿 vs 人工终稿」提炼新规则更新 Skill | 降低单条回复耗时，持续提高一次通过率 |
| **阶段 3：完整版融合** | 接入 `social-listening-pipeline` 资料库；视验证结果决定是否接独立受控写网关 | 审核把关与定期抽检公开可见率 | 结合资料库真实素材与观众原话起草回复 | 打包进 `social-listening` 完整版套件 |

## 3. 核心功能范围（第一阶段 MVP）

### 3.1 自定义搜索分组（支持任意垂直领域）

搜索关键词按「分组（Profile）」配置在本地 `config.toml` 里，**支持任意增删改**，每个分组可独立配置：
- `slug`（必填）：小写字母/数字/连字符（`^[a-z0-9][a-z0-9-]{0,63}$`），作为稳定的数据库键、Skill 目录名和 `SKILL.md` 的 `name`（中文展示名可自由修改而不破坏历史关联）；
- `mode`：分组粒度的运行模式——`observe`（默认，阶段 1 纯人工回复 + AI 旁观，服务端强制禁止草稿）或 `assist`（阶段 2，必须已有经人审落盘的 `applied` Skill 后才允许开启）；
- `account_label`：该分组对应的发评主号标签（默认 `"main"`），同主号在分组 A 回复过某帖后，其他分组队列里的同一帖自动标为 `handled_elsewhere`（不污染跳过负样本）；
- `keywords`：一组或多组搜索关键词（同一垂直领域通常要拆多个长尾词去搜）；
- `exclude`：标题/正文/图文字命中即归入「已过滤」分栏的广告/噪音词（阶段 1 不藏帖不丢弃，避免负样本偏差）；
- `skip_reasons`（可选）：该分组自定义的跳过原因胶囊；
- `note_type`：`all`（默认，同时收图文与视频）/ `image` / `video`；
- `sort_by`：`latest`（默认按最新，抢前排）/ `comprehensive`；
- `publish_time`：`day` / `week`（默认）/ `half_year` / `anytime`；
- `skill_dir`（可选）：该分组对应的现役 `SKILL.md` 产物目录（必须在代码仓库之外）。

MVP 在 [config.example.toml](../config.example.toml) 中预置三组可直接开跑的示例配置：
1. **`考编`**：考编求助、事业编备考、省考申论、选岗纠结、在职时间安排等；
2. **`留学择校`**：留学择校求助、选校纠结、offer 比较、院校课程对比、硕士定位等；
3. **`白领AI教培`**：职场学 AI 入门、AI 办公工具求助、零基础报班值不值、打工人提效等。

### 3.2 小红书只读找帖与读图

- **采集方式**：沿用 `social-listening-pipeline` 已验证的纯标准库真实浏览器 CDP 方案（不碰 Playwright 指纹，不硬算逆向签名），同时把采集抽象成可插拔的 `CueSource` 接口（方便随时对照或切换 `OpenCLI`、手工粘贴链接导入等来源）。
- **必须补齐的能力**：
  - 放开图文笔记（`normal`）与视频笔记（`video`），不跳过图文；
  - 确认搜索页「排序依据 / 笔记类型 / 发布时间」筛选确实生效后再收卡片，避免混入旧综合结果；
  - 提取正文 `desc`、按顺序的配图链接 `image_urls`、话题标签、发布时间、点赞/评论数与前 N 条热评；
  - 对首图（及必要时的内页图）走可配置的视觉模型或 OCR 提取图内文字 `image_texts`，解决“问题全在图里、正文没写清楚”的问题；
  - 记录 `xsec_token` 仅作本地短期跳转辅助，入库主键只认稳定的 `(platform, note_id)`；跨次运行按已入库 ID 自动去重。

### 3.3 本机旁观工作台（阶段 1 界面）

本机回环地址 `127.0.0.1` 启动的轻量化 Web 界面（带随机令牌鉴权，与 `social-listening-pipeline` 一致）：
- **左栏（原帖全貌）**：按分组与发布时间展示待处理求助帖队列；点开一条可见标题、正文、首图/配图及识别出的图内文字、已有热评（判断是否已被答透）、「在浏览器打开原帖」按钮。
- **右栏（人工操作区）**：
  - 阶段 1 为干净的**纯手工回复输入框**（不展示干扰性的 AI 草稿）；
  - 可选填写一句简短备注（例如“故意没提产品，只纠正误区”或“问得太泛，先反问背景”），帮助 AI 理解你的判断逻辑；
  - 三个核心按钮：
    - **「复制并标记已交接」**：把你的回复复制到剪贴板、记录为旁观学习正样本，状态置为 `handed_off`，你直接去小红书原生端粘贴发送；
    - **「跳过」**：顺手选个原因（`机构软广` / `已被答透` / `非求助帖` / `不在能力范围` / `其他`），记录为筛选负样本，后续帮 AI 学会过滤同类噪音；
    - **「记录公开可见结果」**（可选回填）：抽检发出去的评论在小号视角是否可见（`publicly_verified` / `shadowbanned` / `unknown`），积累真实风控基线数据。

### 3.4 旁观学习与 Skill 蒸馏

- **旁观记录（SQLite）**：每一条经你处理过的帖子都完整保留 `(原帖内容 + 图文字 + 热评, 动作 reply/skip, 人工回复正文, 跳过原因/备注)`。
- **第一版 Skill 提炼（阶段 1 → 阶段 2 的门槛）**：
  - 某个分组攒够一定数量的人工样本（建议 20～30 条回复 + 若干跳过样本）后，运行一条命令行蒸馏任务；
  - 大模型通读样本，按结构提炼出一份带变更说明的草案，分两部分：
    1. **`SKILL.md`**：你判断“哪些帖值得回/直接跳过”的标准、回复结构、说话口吻与字数习惯、安全收尾方式、明确禁区；
    2. **`references/`**（按需）：高频被问到的专业知识点对比与真实问答范例（强制标明适用范围与时间节点，避免政策/项目信息过期）；
  - **人工审阅后才落盘**，保留旧版本备份（Git 管版本），随时可回滚。
- **阶段 2 的持续迭代**：切入草稿模式后，继续记录 `(AI 初稿, 人工终稿, 备注)`，按 Diff 定期提炼规则补丁更新 `SKILL.md`（参考 `writing-style-skill` 的 original/final 对比思路）。

## 4. 数据结构与状态机

核心实体保存在仓库外的本机 SQLite（WAL 模式，Schema v1 全部声明外键与 CHECK 约束，详见 [ARCHITECTURE.md](ARCHITECTURE.md)）：

| 表 / 视图 | 用途 | 关键字段 |
|---|---|---|
| `runs` | 每次找帖任务与停批原因 | `run_id, profile_key, platform, keyword, status, stop_reason, filter_verified, found_count, new_count, detail_pages, stale_count` |
| `cues` | 平台内容事实（不含业务分组状态） | `(platform, note_id)` 主键、`origin, url, note_type, title, body, tags_json, author_*, published_at, likes, collects, comments_count, shares, raw_json` |
| `note_access` | 小号临时访问凭证（独立隔离、不导出） | `(platform, note_id)` 主键、`xsec_token, xsec_source, observed_at` |
| `cue_images` | 按序号对齐的图片缓存与读图文字 | `(platform, note_id, idx)` 主键、`image_key, url, local_relpath, mime, bytes, sha256, fetch_status, ocr_text, ocr_backend, ocr_status` |
| `cue_comments` | 原帖已有热评与二级回复 | `(platform, note_id, comment_id)` 主键、`text, likes, author_name, parent_id, rank, published_at` |
| `profile_cues` | 分组队列与初筛状态（按 `slug` 隔离） | `(profile_key, platform, note_id)` 主键、`source_keyword, status(new/filtered/expired/handled_elsewhere/drafted/handed_off/skipped), triage_score, triage_reason` |
| `observations` | 只追加的人工操作旁观记录 | `obs_id, client_action_id UNIQUE, profile_key, platform, note_id, action, phase, draft_id, draft_visible, human_reply, skip_reason, human_note, supersedes_obs_id` |
| `drafts` | 阶段 2 AI 草稿记录 | `draft_id, profile_key, platform, note_id, skill_version_id NOT NULL, model, prompt_hash, draft_text, evidence_json, status` |
| `deliveries` | 一条观察对应一条交接记录 | `delivery_id, obs_id UNIQUE, platform, note_id, account_label, mode(manual_handoff), status(handed_off/posted/publicly_verified/not_visible/deleted/unknown), posted_text` |
| `visibility_checks` | 只追加的公开可见抽检历史 | `check_id, delivery_id, checker(manual/small_account), result(visible/not_found/note_gone/unknown), matched_comment_id, similarity, note` |
| `skill_versions` | Skill 提案、生效与回滚审计 | `version_id, profile_key, slug, kind, parent_version_id, status, content_sha256, proposal_path, backup_dir, sample_count, obs_watermark` |
| `risk_cooldowns` | 触发风控/登录失效的持久冷却表 | `platform, until, reason, run_id, set_at` |
| `v_effective_observations` / `v_export_cues` | 有效学习样本视图 / 脱敏导出视图 | 蒸馏只读最新有效观察；导出视图排除 `manual`、凭证与人工回复 |

状态流转严格区分：
- 阶段 1（`mode = "observe"`）：`new` / `filtered` → `handed_off`（或 `skipped`；同主号其他分组标 `handled_elsewhere`）→ `posted` → 抽检记录入 `visibility_checks`；
- 阶段 2（`mode = "assist"`）：`new` → `drafted` → `handed_off` / `skipped`。

## 5. 给 `social-listening-pipeline` 预留的四大接口

本仓库定位为独立可运行的轻量工具，但从第一天起就在代码中固定以下契约（见 [interfaces.py](../src/comment_section_cuecraft/interfaces.py)），确保未来打包进 `social-listening` 完整版时不返工：

1. **统一内容标识契约**：与 `social-listening-pipeline` 保持一致的 `(platform, note_id)` 主键（对应其 `(platform, video_id)`）和 `raw_json` 完整落盘策略，跨模块联动零转换成本。
2. **可插拔线索源契约（`CueSource`）**：采集层只通过 `search_cues(profile, keyword, limit)` 与 `fetch_cue_detail(ref)` 输出统一 `Cue` 对象；未来既可以直接复用 `social-listening-pipeline` 抽出来的浏览器模块，也可以挂接 `OpenCLI` 或人工粘贴导入。
3. **只读知识源契约（`KnowledgeProvider`）**：预留 `search_evidence(query, limit)` 和 `topic_brief(query)` 接口，配置区已留好 `[social_listening]` 段。阶段 1 默认关闭、独立运行；完整版优先通过 MCP stdio 调用 `social-listening-pipeline` 的 `search_videos` / `topic_brief`，直连只读 SQLite 仅作兜底且严格锁定 `user_version == 4`（即连即关），让 AI 起草专业答疑时能查证同行案例与观众原话。
4. **标准产出与面板边界**：蒸馏产物严格遵循标准 `SKILL.md` + `references/` 格式（可直接装进 WorkBuddy / Claude Code / Codex）；本机工作台走回环 JSON 接口，未来可直接嵌入完整版桌面/Web 工作台作为独立标签页。

## 6. 必须守住的红线

| 红线 | 具体做法 |
|---|---|
| **读写账号隔离** | 找帖采集必须用小号与独立浏览器资料目录；回复必须由主号在小红书原生端手动完成，绝不拿主号做高频搜索翻页 |
| **代码与数据分离** | 数据库、首图缓存、旁观样本、登录态、本机 `config.toml` 一律存在仓库外的 `data_dir`，代码层面启动即校验拒绝落在仓库内 |
| **遇到风控立刻停** | 碰到验证码页、`300017/300031` 或页面限制提示立刻停止当次找帖，不自动重试硬撞 |
| **阶段 1 绝不自动发评** | 不引入自动发评或自动私信逻辑；回复以真实专业干货为主，不写引流违禁词、外部联系方式或绝对化承诺 |
| **单线程随机节流** | 每次找帖请求单线程串行执行，默认随机间隔 3～10 秒 |
| **蒸馏变更必经人审** | 蒸馏出的 `SKILL.md` 补丁先输出草案供人审阅，确认后才落盘并保留版本备份 |

## 7. 第一阶段 MVP 怎么算做完

| 检查项 | 验收标准 |
|---|---|
| 1. 自定义分组跑通 | 不改代码，在 `config.toml` 里增删改关键词分组即可生效；默认三组预设（`考编`、`留学择校`、`白领AI教培`）可直接加载 |
| 2. 找帖与读图跑通 | 用小号按任一关键词搜出最新图文/视频求助帖，成功提取正文、首图文字和已有热评并去重入库 |
| 3. 人工旁观闭环跑通 | 在本机工作台完成至少 20 条真实帖子的「手写回复→复制交接」或「跳过」，样本完整落入 SQLite |
| 4. 首版 Skill 蒸馏跑通 | 运行蒸馏命令，从这批人工样本生成结构清晰、贴合本人内容与风格的第一版 `SKILL.md`，人审后落盘并可被 WorkBuddy / Claude Code 读取 |
| 5. 接口与安全检查通过 | 自动化测试全过；换空数据目录、不填任何账号也能跑通全套单测；仓库零数据、零配置泄漏 |
