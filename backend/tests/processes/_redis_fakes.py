"""进程测试共享的最小 Redis pipeline 替身（WATCH/MULTI 的同步语义）。"""

from __future__ import annotations

from typing import Any


class FakePipeline:
    """最小 WATCH/MULTI 替身：读走 client，写延迟到 execute。"""

    def __init__(self, client: Any) -> None:
        self.client = client
        self.ops: list[tuple[str, object, object | None]] = []

    def watch(self, _key: object) -> None:
        return None

    def unwatch(self) -> None:
        return None

    def reset(self) -> None:
        self.ops.clear()

    def get(self, key: object) -> object:
        return self.client.get(key)

    def multi(self) -> None:
        return None

    def set(self, key: object, value: object, **_options: object) -> None:
        self.ops.append(("set", key, value))

    def delete(self, key: object) -> None:
        self.ops.append(("delete", key, None))

    def execute(self) -> list[object]:
        for op, key, value in self.ops:
            if op == "set":
                self.client.values[key] = value
            else:
                self.client.delete(key)
        self.ops.clear()
        return []
