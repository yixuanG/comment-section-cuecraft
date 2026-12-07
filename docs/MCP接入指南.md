# MCP 接入指南

`comment-section-cuecraft` 内置零第三方依赖的本机 **MCP（Model Context Protocol）stdio 服务端**，支持在 Claude Code、Codex CLI、Cursor、Claude Desktop、WorkBuddy、OpenCode、Windsurf、T3 Code 等客户端中直接读取本机求助帖队列、查看缓存配图与 OCR、记录人工旁观回复示范，并在对话中归纳保存 `SKILL.md` 蒸馏提案。

---

## 1. 两种权限模式与安全边界

服务默认以 **`read-only`（只读模式）** 启动；仅在显式指定 `--mode workbench` 时开放 5 个受控本地记录工具。

### 核心安全红线（两种模式均强制执行）

- **零自动发评、零出网、零子进程**：MCP 服务不导入浏览器、采集器或在线大模型客户端，不发起任何外部网络请求，所有评论仍由主号在平台原生客户端手动发出。
- **阶段 1（`mode = "observe"`）绝对不出草稿**：`observe` 分组的工具返回中不含任何草稿键（`draft` / `draft_text`）；`record_observation` 严禁关联 AI 草稿（携带 `draft_id` 或 `draft_visible` 会被直接拦截）。
- **人工亲口确认原则**：只有你本人在对话中明确写出回复正文或指定跳过原因时，客户端才可调用 `record_observation`，禁止模型臆断代填。
- **Skill 提案只保存、不直接覆盖现役目录**：`save_skill_proposal` 只向 `skill_history` 写入待审阅提案并返回 Diff 与 `apply_command`，必须由你本人在终端执行 `cuecraft apply-skill` 才会原子落盘生效。
- **全出口自动脱敏**：所有返回自动剥离小号临时访问参数、接口配置密钥与本机 `data_dir` / `skills_dir` 绝对路径。

### 开放工具一览（共 13 个）

| 工具名 | 所属模式 | 读写属性 | 用途说明 |
|---|---|---|---|
| `get_status` | `read-only` / `workbench` | 只读 | 查看配置与数据库就绪状态、各分组模式、队列计数、样本汇总与平台冷却期（未初始化时返回引导步骤） |
| `list_queue` | `read-only` / `workbench` | 只读 | 按分组、状态与关键词分页浏览求助帖线索队列摘要 |
| `get_cue` | `read-only` / `workbench` | 只读 | 查看单条求助帖正文、配图 OCR 文字、前 20 条热评、历史观察与交接记录 |
| `get_cue_image` | `read-only` / `workbench` | 只读 | 读取已缓存的本地配图（≤ 2 MiB 且宽高 < 8000 px）与对应 `ocr_text` |
| `get_training_samples` | `read-only` / `workbench` | 只读 | 按 `obs_id` 从新到旧游标翻页读取有效人工回复与跳过样本 |
| `get_skill` | `read-only` / `workbench` | 只读 | 读取分组当前已生效的 `SKILL.md` 与 `references/*.md` 并核验 SHA256 指纹 |
| `list_skill_versions` | `read-only` / `workbench` | 只读 | 列出分组的 Skill 提案、生效与回滚版本历史元数据 |
| `get_skill_proposal` | `read-only` / `workbench` | 只读 | 读取并核验指定待审阅提案全文、Unified Diff 与终端 `apply_command` |
| `import_cue` | 仅 `workbench` | 受控写 | 离线手工导入单条求助帖标题、正文、链接或配图文字入队 |
| `record_observation` | 仅 `workbench` | 受控写 | 幂等记录用户亲口确认的人工回复或跳过理由（自动附加 `mcp:<client>:` 前缀） |
| `mark_delivery_posted` | 仅 `workbench` | 受控写 | 回填主号在原生端实际发出后的定稿正文与评论编号 |
| `record_visibility_check` | 仅 `workbench` | 受控写 | 追加一条人工（`manual`）核验的评论公开可见性记录 |
| `save_skill_proposal` | 仅 `workbench` | 受控写 | 校验乐观基线、样本水位与 frontmatter 后保存 Skill 提案（单会话限 20 次） |

此外还提供：
- **Resources**：`cuecraft://skills/{slug}/SKILL.md`（仅暴露已生效且磁盘 SHA256 校验通过的分组 Skill）。
- **Prompts**：`review_queue`（双模式均开放）、`observe_session` 与 `propose_skill`（仅 `workbench` 模式开放）。

> 小号扫码登录（`cuecraft login`）、按关键词抓取新帖（`cuecraft fetch`）、补跑读图（`cuecraft read-images`）、小号可见性抽检（`cuecraft verify-visibility`）以及应用/回滚 Skill（`cuecraft apply-skill` / `cuecraft rollback-skill`）请始终在终端通过 `cuecraft` 命令执行。

---

## 2. 生成配置并快速接入各类客户端（Harness）

使用 `cuecraft mcp-config` 可按客户端格式直接生成隔离态启动配置（统一使用 `python -I -m comment_section_cuecraft.mcp_server` 防止当前工作目录同名脚本劫持，**只打印到 stdout，绝不自动改写客户端配置文件，也不导出任何环境变量或密钥**）。

如需开启对话内记录观察与保存 Skill 提案，在下方命令末尾加上 `--mode workbench` 即可（默认 `--mode read-only`）。

### Claude Code

```bash
# 生成并直接执行用户级注册命令
eval "$(uv run cuecraft mcp-config --format claude-code --mode workbench)"
```

### Codex CLI

```bash
# 打印 TOML 配置段，粘贴到 ~/.codex/config.toml
uv run cuecraft mcp-config --format codex --mode workbench
```

### Cursor

```bash
# 打印 JSON 配置段，合并到 ~/.cursor/mcp.json 或项目 .cursor/mcp.json
uv run cuecraft mcp-config --format cursor --mode workbench
```

### Claude Desktop

```bash
# 打印 JSON 配置段，合并到 claude_desktop_config.json
# macOS 路径：~/Library/Application Support/Claude/claude_desktop_config.json
uv run cuecraft mcp-config --format claude-desktop --mode workbench
```

### WorkBuddy

```bash
# 打印 JSON 配置段，粘贴到 WorkBuddy 的 MCP 服务配置中
uv run cuecraft mcp-config --format workbuddy --mode workbench
```

**WorkBuddy 排障提示**：如果桌面端接入后提示 `tool catalog unavailable`，请在该 MCP 服务的配置对象内补充 `"connection_origin": "environment"` 字段，保存后重启 WorkBuddy 即可恢复工具目录加载：

```json
{
  "mcpServers": {
    "cuecraft": {
      "command": "/path/to/.venv/bin/python",
      "args": [
        "-I",
        "-m",
        "comment_section_cuecraft.mcp_server",
        "--config",
        "/Users/you/.config/comment-section-cuecraft/config.toml",
        "--mode",
        "workbench"
      ],
      "connection_origin": "environment"
    }
  }
}
```

### OpenCode

```bash
# 打印 OpenCode 配置段，合并到 ~/.config/opencode/opencode.json 或项目 opencode.json
uv run cuecraft mcp-config --format opencode --mode workbench
```

### Windsurf

```bash
# 打印 JSON 配置段，合并到 ~/.codeium/windsurf/mcp_config.json
uv run cuecraft mcp-config --format windsurf --mode workbench
```

### T3 Code

T3 Code 底层分别调用 Claude Code 或 Codex 等后端，按所用后端直接使用上方的 `--format claude-code` 或 `--format codex` 即可；如需在配置文件中手动填写 `command` 与 `args`，也可打印通用 JSON 段参考：

```bash
uv run cuecraft mcp-config --format json --mode workbench
```

---

## 3. 一条命令验证本地 MCP 握手（冒烟测试）

无需提前创建配置文件，也可以直接在终端用一条管道命令验证 `initialize` 协议握手与 `get_status` 调用：

```bash
printf '%s\n%s\n%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"smoke-test","version":"1.0"}}}' \
  '{"jsonrpc":"2.0","method":"notifications/initialized"}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"get_status","arguments":{}}}' \
  | uv run cuecraft mcp --mode read-only
```

正常情况下：
- **stdout** 只输出两行紧凑合法的 JSON-RPC 响应帧（第一行为 `initialize` 协商结果，第二行为 `get_status` 状态结果）；
- **stderr** 输出两行不含任何参数或正文的耗时审计日志。
