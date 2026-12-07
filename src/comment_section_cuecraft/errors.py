"""统一异常分层。

保持与姐妹项目 social-listening-pipeline 一致的语义边界：
- RiskControl / LoginRequired：整批采集立刻停止，不自动重试。
- ItemUnavailable：单条内容不可用，标记跳过，继续下一条。
- CollectError：单条拉取失败，记日志并在连续失败过多时停批。
"""

from __future__ import annotations


class CuecraftError(Exception):
    """项目内业务异常基类。"""


class RiskControl(CuecraftError):
    """平台风控：限流、要求验证码、账号异常。整批立刻停下，不重试。"""


class LoginRequired(CuecraftError):
    """缺少登录态或登录已失效。整批立刻停下，提示重新登录小号。"""


class ItemUnavailable(CuecraftError):
    """单条笔记不可用（已删除、仅作者可见、地区受限等）。跳过并继续。"""


class ToolMissing(CuecraftError):
    """外部依赖或本机浏览器未安装。"""


class CollectError(CuecraftError):
    """单条采集失败（网络抖动、页面结构未加载完等）。"""


class BrowserError(CuecraftError):
    """浏览器调试协议（CDP）连接或脚本执行失败。"""


class LLMUnavailable(CuecraftError):
    """大模型接口未配置、鉴权失败或不可达。"""


class LLMBusy(CuecraftError):
    """大模型接口暂时限流或过载。"""


class LLMOutputError(CuecraftError):
    """大模型返回内容被拒或无法解析为约定结构。"""
