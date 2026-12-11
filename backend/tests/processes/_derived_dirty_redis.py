"""dirty 标记测试共享的最小 Redis 替身（get/set + TTL 记录）。"""

from __future__ import annotations


class FakeDirtyRedis:
    """只覆盖 dirty 标记用到的 get/set，记录 set 的 ex。"""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.ttls: dict[str, int | None] = {}

    def get(self, key: str) -> str | None:
        return self.values.get(key)

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.values[key] = value
        self.ttls[key] = ex
