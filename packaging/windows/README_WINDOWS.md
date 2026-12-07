# comment-section-cuecraft Windows / WorkBuddy 一键交付包

本交付包内置离线 Wheel（`comment-section-cuecraft` 与唯一依赖 `filelock`），无需克隆源码、无需连接 PyPI 即可在 Windows 10/11 上完成安装并接入 WorkBuddy。

## 前置要求

- Windows 10 / 11
- 已安装 **Python 3.11+**（或 `uv`）。如果本机尚未安装 Python，可在 PowerShell 运行：
  ```powershell
  winget install -e --id Python.Python.3.12
  ```

## 一键安装

将压缩包解压到任意文件夹后，在解压目录打开 PowerShell 运行（或直接把一键 Prompt 发给 WorkBuddy 自动执行）：

```powershell
# 默认开启 workbench 模式（13 个工具：查询 + 手工导入/记录旁观样本/保存 Skill 提案）
powershell -NoProfile -ExecutionPolicy Bypass -File .\install_workbuddy.ps1

# 若仅需纯只读模式（8 个查询工具）
powershell -NoProfile -ExecutionPolicy Bypass -File .\install_workbuddy.ps1 -Mode read-only
```

也可以直接双击 `install_workbuddy.bat`。

## 安装后会发生什么

1. 在 `%LOCALAPPDATA%\comment-section-cuecraft\venv` 建立独立 Python 虚拟环境并离线安装程序（安装完成后即使删掉解压目录也不影响运行）。
2. 若 `%USERPROFILE%\.config\comment-section-cuecraft\config.toml` 不存在，则从随包 `config.example.toml` 创建（**已有配置绝不覆盖**），并运行 `cuecraft init` 初始化 `%USERPROFILE%\comment-section-cuecraft-data` 数据库与目录。
3. 自动备份并合并写入 `%USERPROFILE%\.workbuddy\mcp.json` 中的 `mcpServers.cuecraft`（保留你已配置的其他 MCP 服务）。
4. 自动执行一次真实 stdio MCP 握手（`initialize` → `tools/list` → `get_status`）验证安装可用。

## 重启与排障

- 安装完成后，**重启 WorkBuddy**（或在 MCP 设置中刷新服务列表），在对话中说「调用 cuecraft 的 get_status 检查工作台状态」即可开始测试。
- **WorkBuddy 桌面端排障**：如果设置中显示服务已配置，但对话里提示 `tool catalog unavailable`，请重新运行以下命令补充 `"connection_origin": "environment"`，再完全退出 WorkBuddy 重开：
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File .\install_workbuddy.ps1 -Mode workbench -WithConnectionOrigin
  ```
- **安全边界**：MCP 服务全程离线零出网、绝不自动发评；阶段 1（`observe`）绝不生成或返回 AI 草稿；`save_skill_proposal` 只保存待审提案，必须由你在终端执行返回的 `cuecraft apply-skill` 命令后才会生效。
- 完整工具列表与其他客户端接入方式见随包 `docs/MCP接入指南.md`。
