## 改了什么

## 为什么改

## 怎么验证的

- [ ] `uv run pytest` 通过（含 `test_anti_write_guard.py`）
- [ ] `uv run ruff check .` 通过
- [ ] `uv run python scripts/check_no_data.py` 通过
- [ ] 涉及小红书真号找帖的改动：写明小号实测的关键词与条数

## 有没有动到共用的部分

- [ ] 没有改统一数据格式（`models.py`）和库结构（`db.py`）
- [ ] 改了，已升级 `SCHEMA_VERSION` 并写明旧库迁移方式：
