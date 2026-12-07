# comment-section-cuecraft

社媒评论区专业答疑与回复风格蒸馏工作台。

按自定义关键词分组发现小红书上的真实求助帖（含图文与首图文字），**第一阶段完全由人手工起草并在原生端发出，大模型全程旁观学习，把你的回复内容和回复风格沉淀为可复用的 `SKILL.md`**；等第一版 Skill 靠谱后，第二阶段再切到「AI 出草稿 → 人工校正 → 持续更新 Skill」。

本项目作为独立仓库演进，同时预留了与姐妹项目 `social-listening-pipeline` 的数据、知识库、采集与工作台接口，方便未来打包进完整版。

## 分阶段路线

1. **阶段 1（旁观学习期 · 当前 MVP）**
   - 程序：用小号按自定义关键词只读抓最新求助帖（不限图文/视频），提取首图文字和已有热评，排进本机队列。
   - 人：在本机工作台看原帖并手工写回复，复制后由主号在小红书原生界面发出；不想回的帖子顺手点跳过。
   - AI：全程旁观记录每一条“什么帖该回/不该回、你怎么回”，攒够一批样本后提炼出第一版 `SKILL.md`。
2. **阶段 2（草稿校正期）**
   - AI 加载 `SKILL.md` 为新求助帖打草稿，人继续校正并手动发；每次修改的 `初稿 vs 终稿` 继续反哺 Skill 迭代。
3. **阶段 3（按需扩展与并入完整版）**
   - 公开可见率与真实咨询转化跑通后，再评估独立受控写入通道；通过预留接口挂接 `social-listening-pipeline` 的本地资料库和完整版工作台。

## 文档

- [需求文档（PRD）](docs/PRD.md)
- [冻结架构与模块契约（ARCHITECTURE）](docs/ARCHITECTURE.md)
- [开发计划（PLAN）](docs/PLAN.md)
- [工作台与旁观学习使用指南](docs/工作台与旁观学习指南.md)
- [MCP 接入指南](docs/MCP接入指南.md)
- [小红书只读找帖与风控说明](docs/小红书.md)
- [参与开发（CONTRIBUTING）](CONTRIBUTING.md)
- [配置示例](config.example.toml)

## 快速开始

```bash
uv sync
cp config.example.toml ~/.config/comment-section-cuecraft/config.toml
# 按需修改仓库外的 data_dir / skills_dir、分组 keywords 与 [llm] 配置

# 1. 初始化数据目录与数据库，查看当前分组配置
uv run cuecraft init
uv run cuecraft profiles

# 2. 用采集专用小号扫码登录小红书，并按分组只读抓取最新求助帖（含首图缓存与读图）
uv run cuecraft login xiaohongshu
uv run cuecraft fetch --profile kaobian
# 或无需登录态，直接手工导入单条求助帖链接/文本
uv run cuecraft import-cue --profile kaobian --title "求助帖标题" --body "正文" --image-text "首图文字"

# 3. 启动本机工作台（仅绑 127.0.0.1）：查看原帖与热评，手工写回复复制后由主号原生端发出
uv run cuecraft ui

# 4. 攒够一批旁观回复与跳过样本后，生成 SKILL.md 提案，人工审阅无误后按版本号原子落盘生效
uv run cuecraft distill --profile kaobian
uv run cuecraft apply-skill --profile kaobian --version 1

# 5. 进入阶段 2：在 config.toml 将该分组改为 mode = "assist"，按现役 Skill 生成草稿供人工校正
uv run cuecraft draft --profile kaobian

# 6. 可选：生成 MCP 配置接入 Claude Code / Codex / Cursor / WorkBuddy / T3 Code
uv run cuecraft mcp-config --format json --mode read-only
```

## 常用命令速查

| 命令 | 说明 |
|---|---|
| `cuecraft init` | 初始化仓库外 `data_dir`、`skills_dir`、`skill_history` 与 SQLite 数据库 |
| `cuecraft profiles` | 列出所有自定义分组的 `slug`、阶段模式、筛选条件与关键词 |
| `cuecraft status` | 查看线索总量、各分组待处理数、有效回复/跳过样本、已生效 Skill 与当前冷却期 |
| `cuecraft login xiaohongshu` | 打开独立浏览器窗口供采集小号扫码登录（登录成功后自动清理登录失效类冷却） |
| `cuecraft fetch --profile <slug\|名称>` | 按分组只读搜索最新帖、缓存配图并运行 OCR（可选 `--keyword`、`--limit`、`--no-images`、`--no-ocr`、`--force`） |
| `cuecraft import-cue --profile <slug\|名称>` | 手工导入单条链接或文本入队（支持 `--title`、`--body`、`--url`、多条 `--image-text` 与 `--comment`） |
| `cuecraft read-images` | 对尚未缓存或待识别的配图补跑安全下载与 OCR（支持 `--profile`、`--platform`、`--note-id`、`--limit`） |
| `cuecraft ui` | 启动本机 Web 工作台（可选 `--port`、`--no-browser`；`observe` 模式强制禁止 AI 草稿） |
| `cuecraft distill --profile <slug\|名称>` | 提炼并保存 `SKILL.md` 提案与 Diff（自动切换冷启动 / 修改 Diff 模式，绝不直接覆盖现役目录） |
| `cuecraft apply-skill --profile <slug\|名称> --version <id>` | 校验提案 SHA256 指纹与基线后，原子应用人工审阅过的提案版本（不重新调用模型） |
| `cuecraft rollback-skill --profile <slug\|名称>` | 校验现役目录与历史快照 SHA256 指纹后回滚至上一版 Skill（支持连续回滚，`--force` 忽略手改校验） |
| `cuecraft draft --profile <slug\|名称>` | 阶段 2（仅 `mode = "assist"` 且已有生效 Skill）批量或按 `--note-id` 生成回复草稿 |
| `cuecraft verify-visibility` | 用采集小号只读抽检已交接/已发出评论在原帖下是否公开可见（写入 `visibility_checks`） |
| `cuecraft clear-cooldown --platform <平台>` | 人工确认恢复后手动清除指定平台的风控或登录冷却保护记录 |
| `cuecraft mcp` / `cuecraft-mcp` | 启动本机 MCP stdio 协议服务（默认 `--mode read-only`，可选 `--mode workbench` 与 `--config`） |
| `cuecraft mcp-config` | 生成 Claude Code、Codex、Cursor、Claude Desktop、WorkBuddy、OpenCode、Windsurf 等客户端的 MCP 接入配置 |

## 安全与合规边界

- 数据目录、登录态与本机配置强制放在仓库目录之外，不进 Git。
- 只读找帖使用小号与独立浏览器资料目录，发评由主号在原生端手动完成，读写账号物理隔离。
- 不含绕过平台验证或自动批量群发逻辑；遇到验证码或风控信号立刻停止。
- 仅面向真实专业答疑与个人知识沉淀，遵守各平台服务条款与社区规范。
