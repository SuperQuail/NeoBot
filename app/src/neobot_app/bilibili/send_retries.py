"""按消息记录发送返回失败次数；生成/传输异常由调用方保留原有重试语义。"""

from __future__ import annotations

from typing import Any

from neobot_app.bilibili._compat import RecentIds


class SendRetries:
    """有界发送失败记录，与监控器的去重窗口保持一致。"""

    def __init__(self, limit: int = 3, max_seen: int = 2000) -> None:
        self.limit = max(1, int(limit or 3))
        self._max_seen = max(1, int(max_seen))
        self.failures: dict[str, int] = {}
        self.unreplyable = RecentIds(max_seen)

    def failed(self, key: str) -> bool:
        count = self.failures.get(key, 0) + 1
        if count >= self.limit:
            self.failures.pop(key, None)
            self.unreplyable.add(key)
            return True
        if key not in self.failures and len(self.failures) >= self._max_seen:
            self.failures.pop(next(iter(self.failures)))
        self.failures[key] = count
        return False

    def clear(self, key: str) -> None:
        self.failures.pop(key, None)

    def restore(self, data: dict[str, Any]) -> None:
        for key in data.get("unreplyable") or []:
            if text := str(key or "").strip():
                self.unreplyable.add(text)
        counts = data.get("send_failures") or {}
        if isinstance(counts, dict):
            for key, count in counts.items():
                if not isinstance(count, int) or count <= 0:
                    continue
                text = str(key or "").strip()
                if not text or text in self.unreplyable:
                    continue
                if count >= self.limit:
                    self.unreplyable.add(text)
                else:
                    if text not in self.failures and len(self.failures) >= self._max_seen:
                        self.failures.pop(next(iter(self.failures)))
                    self.failures[text] = count

    def state(self) -> dict[str, Any]:
        return {
            "send_failures": dict(self.failures),
            "unreplyable": self.unreplyable.keys(),
        }
