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
- [小红书只读找帖与风控说明](docs/小红书.md)
- [参与开发（CONTRIBUTING）](CONTRIBUTING.md)
- [配置示例](config.example.toml)

## 快速开始（当前为阶段 0 骨架）

```bash
uv sync
cp config.example.toml ~/.config/comment-section-cuecraft/config.toml
# 按需修改 data_dir、keywords 与 llm 配置
uv run cuecraft init
uv run cuecraft profiles
uv run cuecraft status
```

## 安全与合规边界

- 数据目录、登录态与本机配置强制放在仓库目录之外，不进 Git。
- 只读找帖使用小号与独立浏览器资料目录，发评由主号在原生端手动完成，读写账号物理隔离。
- 不含绕过平台验证或自动批量群发逻辑；遇到验证码或风控信号立刻停止。
- 仅面向真实专业答疑与个人知识沉淀，遵守各平台服务条款与社区规范。
