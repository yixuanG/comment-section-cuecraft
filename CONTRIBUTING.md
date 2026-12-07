# 参与开发

## 第一次上手

```bash
uv sync
uv run pytest                          # 不需要任何账号，也不发真实网络请求
uv run ruff check .
uv run python scripts/check_no_data.py
```

三条都通过，环境就没有问题。

## 四条硬规则

1. **阶段 1/2 严禁引入自动发评或键盘注入写操作。** [test_anti_write_guard.py](tests/test_anti_write_guard.py) 会自动扫描 `src/`，任何发评接口或自动输入逻辑都会导致测试失败。
2. **数据、图片缓存、Skills 与登录信息绝不进仓库。** 数据库、缓存图片、浏览器资料目录、蒸馏产物和 `config.toml` 都必须放在仓库之外。提交前务必运行 `uv run python scripts/check_no_data.py`。
3. **不提交绕过平台验证的代码。** 遇到验证码、滑块、频控或账号异常，必须立即停批并写入持久冷却期 `risk_cooldowns`，交由人处理。
4. **改表结构必须同步版本与迁移说明。** 改动 [models.py](src/comment_section_cuecraft/models.py) 或 [db.py](src/comment_section_cuecraft/db.py) 需保持与姐妹项目 `social-listening-pipeline` 的 `(platform, note_id)` 契约兼容。

## 不要写死个人环境

大模型地址、密钥（优先通过 `api_key_env` 读取）、OCR 后端、数据目录和关键词分组全部从配置读取。代码中不出现个人本机路径、固定垂直领域逻辑或真实账号信息。

## 代码风格

`ruff` 管格式和常见错误（见 [pyproject.toml](pyproject.toml)）。注释与文档保持简洁中文，直奔主题。
