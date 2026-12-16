"""按需加载技能的「激活清单」跨管线记忆（进程内注册表）。

背景：模型可见的 tools 数组里包含 skill 工具（常驻技能 + 本轮已按需加载的技能）。
`SkillToolActivation._activated` 挂在每个管线新建的 executor 上，管线重建
（群聊静默超时、新事件触发重建）后激活清单清零：

- 上一轮模型看到的 tools 含已加载技能工具，新管线第一轮又退回基础集；
  请求的 tools 段变化 → 前缀缓存被打破；
- 每次重建都要模型重新 `skills__load_tools`，来回抖动。

因此这里按「会话键」（queue_key）记住激活清单，重建后的新管线在构建工具表
之前恢复它。

持久性：**进程内、重启即丢**。这是有意的——Agno 会话历史也存在本地 db，
进程重启后上一轮的 tools 数组本就无从对齐（旧历史可能已被清理/重建），
再坚持恢复反而与当前可见技能集合失配。会话被压缩重写、Agno 会话被清掉时
调用方会显式 `forget_skill_activation` 丢弃记忆。

表容量：最多保留 `MAX_REMEMBERED_SESSIONS` 个会话，超出时淘汰最旧的
（LRU：每次写入都会把该键移到末尾）。
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable

#: 记忆中最多保留的会话数；超出淘汰最旧的会话。
MAX_REMEMBERED_SESSIONS = 256

#: queue_key → 已激活技能名（去重、排序后的小写归一结果）。
_ACTIVATED_BY_SESSION: OrderedDict[str, list[str]] = OrderedDict()


def _normalize(names: Iterable[str]) -> list[str]:
    """去空白、去掉空串、去重并排序；保持大小写原样（技能名区分大小写）。"""
    cleaned = {str(name).strip() for name in names or ()}
    cleaned.discard("")
    return sorted(cleaned)


def remember_skill_activation(queue_key: str, names: Iterable[str]) -> None:
    """记住某个会话当前的已激活技能名。

    名单为空（或去空白后为空）时把它从表中删掉：无激活清单即无需恢复。
    """
    key = str(queue_key or "").strip()
    if not key:
        return
    normalized = _normalize(names)
    if not normalized:
        forget_skill_activation(key)
        return
    _ACTIVATED_BY_SESSION[key] = normalized
    # 移到最后，表示「最近使用」，淘汰时从最前开始。
    _ACTIVATED_BY_SESSION.move_to_end(key)
    while len(_ACTIVATED_BY_SESSION) > MAX_REMEMBERED_SESSIONS:
        _ACTIVATED_BY_SESSION.popitem(last=False)


def restore_skill_activation(queue_key: str) -> list[str]:
    """取回某个会话已记住的激活名；没有记录返回空列表。"""
    key = str(queue_key or "").strip()
    if not key:
        return []
    names = _ACTIVATED_BY_SESSION.get(key)
    if not names:
        return []
    _ACTIVATED_BY_SESSION.move_to_end(key)
    return list(names)


def forget_skill_activation(queue_key: str) -> None:
    """丢弃某个会话的记忆（上下文被压缩重写、Agno 会话被清空时调用）。"""
    key = str(queue_key or "").strip()
    if not key:
        return
    _ACTIVATED_BY_SESSION.pop(key, None)


def clear_all() -> None:
    """清空整张表（测试隔离用）。"""
    _ACTIVATED_BY_SESSION.clear()
