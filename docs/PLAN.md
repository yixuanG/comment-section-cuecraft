# comment-section-cuecraft：开发计划（PLAN）

日期：2026-12-07　配套文档：[需求文档](PRD.md)

## 开发顺序

先用最轻的骨架定死数据结构和预留接口，再打通「找帖读图 → 本机人工回复旁观 → 提炼第一版 Skill」这条阶段 1 闭环。每一步做完都能独立运行和验证。

| 步骤 | 做什么 | 做完的标志 | 需要你配合的 |
|---|---|---|---|
| **0 建仓与骨架（已完成）** | 建仓、配 `.gitignore`、冻结 Schema v1 与核心契约（`slug`、分组级 `mode`、`cues/profile_cues/cue_images/note_access/visibility_checks/risk_cooldowns`）、安全防线测试 | `uv run pytest` 全过、`ruff` 与 `check_no_data.py` 通过 | — |
| **1 找帖与读图** | 小红书只读 CDP 找帖（`postData` 严格核验最新/图文/时间筛选、防混排、连续超窗中止、`known_ids` 预去重、持久冷却）、安全图片下载缓存（HTTPS+白名单+逐跳防 SSRF+5MB+魔数校验）与本地/视觉模型读图；手工导入兜底 | 全套离线单测通过；用小号实测 1～2 个真实关键词能抓到图文求助帖并去重入库；无登录态时手工导入可跑通 | 用小号扫码登录一次；实测 1 个关键词 |
| **2 本机旁观工作台** | 本机 Web 工作台（`127.0.0.1`、全请求 Host 校验、严格 CSP、独立 `/app.js`、无 `innerHTML` 防 XSS、图片接口加 CORP+token）：原帖队列、首图与识别文字、热评、阶段 1 服务端强制纯手工回复框、备注、跳过原因、公开可见抽检回填与手工导入 | 全套安全与业务 HTTP 单测通过；打开浏览器可顺手完成查看、手写复制、跳过与抽检回填 | 试用工作台，反馈交互细节 |
| **3 旁观样本蒸馏与阶段 2 起草** | `cuecraft distill`（阶段 1 冷启动 & 阶段 2 修改 Diff 双模式、分隔块输出、本地 `difflib`、`skill_history` 提案与备份隔离、原子替换与 SHA256 回滚）与 `cuecraft draft`（仅 `mode=assist` 且已有 `applied` Skill 时可用） | 蒸馏/回滚/阶段 2 护栏单测全过；攒够 20～30 条真实样本后产出第一版 `SKILL.md` | 攒 20～30 条真实人工回复并审阅第一版 Skill |
| **4 对接 `social-listening-pipeline`** | 实现 `SocialListeningKnowledgeProvider`（MCP stdio 主通道 + SQLite v4 只读即连即关兜底），让阶段 2 起草可引用资料库真实案例与出处 | MCP 子进程与合成 v4 库单测全过；关闭配置时照常独立运行 | 确认完整版打包形态 |

## 整体结构

```
自定义关键词分组（考编 / 留学择校 / 白领AI教培 / 任意自定义）
   │
   ▼
CueSource 采集适配层（默认：小红书只读 CDP 小号；可插拔 OpenCLI / 手工导入）
   │   ├── 搜索：最新 + 图文/视频不限 + 时间窗口
   │   ├── 详情：正文 + 配图 + 已有热评
   │   └── 读图：视觉模型 / OCR 提取首图文字
   ▼
SQLite 本地库（cues / cue_comments / observations / drafts / deliveries）
   │
   ▼
本机旁观工作台（127.0.0.1）
   ├── 阶段 1：人看原帖手工写回复 → 复制后主号原生发出；AI 全程旁观落库
   └── 阶段 2：AI 加载 SKILL.md（+ 可选 social-listening 知识源）出草稿 → 人校正
   │
   ▼
Skill 蒸馏器（cuecraft distill）
   └── 定期把人工示范 / 人工修改 Diff 提炼成 SKILL.md + references/ 补丁（人审后落盘）
```

## 阶段 1 的刻意取舍（现在不做）

- **不做自动发评、不做自动私信**：全部人工原生端粘贴发送，保主号安全并先验证真实公开可见率与转化。
- **阶段 1 默认不展示 AI 草稿**：避免冷启动低质量草稿干扰你自己的表达习惯，先把真实的人工样本攒干净。
- **不强依赖 `social-listening-pipeline` 运行**：通过 `KnowledgeProvider` 接口解耦，当前零依赖可独立跑通。
