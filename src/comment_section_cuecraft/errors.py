"""统一异常分层。

保持与姐妹项目 social-listening-pipeline 一致的语义边界：
- RiskControl / LoginRequired：整批采集立刻停止，写入持久化冷却期，不自动重试。
- FilterNotApplied：搜索筛选条件未能核验生效，停止当前关键词（零入队，不算整批风控）。
- ItemUnavailable：单条内容不可用，标记跳过，继续下一条。
- LockBusy：浏览器资料目录互斥锁被其他进程占用。
"""

from __future__ import annotations


class CuecraftError(Exception):
    """项目内业务异常基类。"""


class RiskControl(CuecraftError):
    """平台风控：限流、要求验证码、账号异常。整批立刻停下，不重试。"""


class LoginRequired(CuecraftError):
    """缺少登录态或登录已失效。整批立刻停下，提示重新登录小号。"""


class FilterNotApplied(CuecraftError):
    """搜索筛选（排序/类型/时间）未核验生效：停掉当前词、绝不混入综合旧帖。"""


class ItemUnavailable(CuecraftError):
    """单条笔记不可用（已删除、仅作者可见、地区受限等）。跳过并继续。"""


class ToolMissing(CuecraftError):
    """外部依赖或本机浏览器未安装。"""


class LockBusy(CuecraftError):
    """互斥锁被另一个进程占用。"""


class CollectError(CuecraftError):
    """单条采集失败（网络抖动、页面结构未加载完等）。"""


class BrowserError(CuecraftError):
    """浏览器调试协议（CDP）连接或脚本执行失败。"""


class LLMUnavailable(CuecraftError):
    """大模型接口未配置、鉴权失败或不可达。"""


class LLMBusy(CuecraftError):
    """大模型接口暂时限流或过载。"""


class LLMOutputError(CuecraftError):
    """大模型返回内容被拒、被长度截断或无法解析为约定结构。"""


class ConflictError(CuecraftError):
    """并发冲突或前置状态已过期（如过期编辑、同账号重复交接、幂等键冲突）。"""
