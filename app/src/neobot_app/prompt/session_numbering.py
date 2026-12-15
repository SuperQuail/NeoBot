"""会话内稳定的消息编号：同一会话跨轮只增不改。

为什么需要它：``MessageNumbering`` 按构造从 1 开始重排。消息队列有容量上限
（默认 200 条，活跃群几分钟就会滚一次），窗口一滑动，窗口内每条消息的编号就整体
平移（``5:`` → ``4:``），上一轮已经渲染出去的历史行文本全变了 —— provider 的
前缀缓存从第一行 user 消息起全部作废。

这里的做法是把编号寄存器提升到「按会话持久」：同一个 message_id 在同一会话里
终生只有一个编号，队列裁剪只丢旧消息、不动其余编号，新消息拿更大的号。编号仍由
``MessageNumbering`` 持有，所以工具参数（``reply_to_number`` / ``msg_number``）的
解析口径不变。

重建点：只有显式重置（``reset``）才让编号重新从 1 开始 —— 会话被清空 / 换新会话。
历史压缩（私聊 compact）**不**重置：检查点里已经引用了旧编号，回退会撞号。
"""

from __future__ import annotations

from collections import OrderedDict
from typing import TYPE_CHECKING, Any, Iterable

if TYPE_CHECKING:  # 仅类型引用：避免 prompt 包在导入期拉起 message 包
    from neobot_app.message.numbering import MessageNumbering

#: 最多同时保留多少个会话的编号寄存器（LRU 淘汰；只影响很久没说话的会话）
DEFAULT_MAX_CONVERSATIONS = 256


class SessionNumberingRegistry:
    """按会话键持久化 ``MessageNumbering``，保证历史行里的编号跨轮不变。"""

    def __init__(self, max_conversations: int = DEFAULT_MAX_CONVERSATIONS) -> None:
        self._max_conversations = max(1, int(max_conversations))
        self._registers: OrderedDict[str, MessageNumbering] = OrderedDict()

    def numbering_for(
        self,
        queue_key: str,
        *,
        bot_account: int | None = None,
        queue: Any = None,
    ) -> "MessageNumbering":
        """取（或新建）该会话的编号寄存器。

        复用时不重置任何已分配编号，只把语境换成本次事件：双通道下同一条队列的
        机器人账号可能不同，而「这条是不是我自己说的」要靠它判断。
        """
        from neobot_app.message.numbering import MessageNumbering

        key = str(queue_key)
        numbering = self._registers.get(key)
        if numbering is None:
            numbering = MessageNumbering(
                bot_account=bot_account, queue=queue, queue_key=key
            )
            self._registers[key] = numbering
        else:
            numbering._bot_account = bot_account
            numbering._queue = queue
            numbering._queue_key = key
            self._registers.move_to_end(key)
        while len(self._registers) > self._max_conversations:
            self._registers.popitem(last=False)
        return numbering

    def retain(self, queue_key: str, keep_ids: Iterable[Any] | None) -> None:
        """丢弃窗口外的 编号<->message_id 映射（``_next_number`` 不回退）。

        只裁剪映射、不回退计数器：仍在窗口里的消息编号保持不变，被裁掉的消息
        本来也已经不在聊天记录里了。``keep_ids`` 为 None 表示不知道窗口内容
        （最小队列替身），此时直接跳过，不要清空。
        """
        if keep_ids is None:
            return
        numbering = self._registers.get(str(queue_key))
        if numbering is None:
            return
        mapping = getattr(numbering, "_mapping", None)
        reverse = getattr(numbering, "_reverse", None)
        if not isinstance(mapping, dict) or not isinstance(reverse, dict):
            return
        keep = set(keep_ids)
        for number, message_id in list(mapping.items()):
            if message_id in keep:
                continue
            mapping.pop(number, None)
            reverse.pop(message_id, None)

    def reset(self, queue_key: str | None = None) -> None:
        """显式重建点丢弃寄存器；下一次从 1 开始编号。"""
        if queue_key is None:
            self._registers.clear()
            return
        self._registers.pop(str(queue_key), None)

    def __len__(self) -> int:
        return len(self._registers)

    def __contains__(self, queue_key: object) -> bool:
        return str(queue_key) in self._registers


def window_message_ids(queue: Any, queue_key: str) -> set[int] | None:
    """当前窗口内可引用的全部 message_id（含被回复消息）。

    返回 None 表示读不到窗口（队列替身没有 ``entries``），调用方应跳过裁剪。
    """
    getter = getattr(queue, "entries", None)
    if not callable(getter):
        return None
    try:
        entries = getter(queue_key)
    except Exception:
        return None
    ids: set[int] = set()
    for entry in entries or ():
        candidates = [
            getattr(entry, "message", None),
            *(getattr(entry, "replied_messages", None) or ()),
        ]
        for item in candidates:
            message_id = getattr(item, "message_id", None)
            if message_id is not None:
                ids.add(message_id)
    return ids
